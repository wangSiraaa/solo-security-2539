"""Sealed-sample evidence collection （封样采集）.

This module is the *collection* side of the sealing station.  Its only
power is to look at physical press sheets and produce a signed evidence
credential; it can never seal or quarantine anything (that authority
lives in :mod:`prooflib.vault`, which is deliberately a separate module
with its own key material).

A credential is derived from the physical object alone:

* every press-sheet side is re-photographed at an independent photo
  position (its own directory -- never the shop's output tree) and
  identified by the raw bytes of that photograph,
* the sheet is folded and read by :mod:`prooflib.foldcheck`, so the
  reading order and the approval verdict come from the pixels, not from
  any label, receipt or index field,
* each physical item (folded main sheets and insert leaves) gets a
  binding fingerprint: the digests of its own photographs plus exactly
  where the contract binds it (fold sequence / flip axis for a folded
  sheet, the ``after_leaf`` slot for an insert leaf),
* the whole document is canonicalized and signed by the *witness* on
  duty with their own Ed25519 key.

Because every claim is a hash of bytes or a position derived from the
pixels, re-labelling an object cannot make a credential fit it, and a
later legitimate re-fold that moves any item changes that item's
fingerprint and is detectable item by item.
"""

import hashlib
import json
import os

from . import foldcheck, keys
from . import manifest as manifest_mod

CREDENTIAL_PROFILE = "sealed-evidence/1"
PHOTO_DOMAIN = b"PROOF-SEAL-PHOTO/1"


def canonical_json(doc):
    """Canonical byte form used for every signed/hashed vault document."""
    return json.dumps(doc, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def photo_digest(photo_bytes):
    """Domain-separated digest of one captured photograph."""
    h = hashlib.sha256()
    h.update(PHOTO_DOMAIN)
    h.update(photo_bytes)
    return h.hexdigest()


def _item_id(prefix, signature_id, seq):
    return "%s-sig%d-%02d" % (prefix, signature_id, seq)


def _bind_signature_items(photo_index, index):
    """Fingerprint every physical item of one folded signature."""
    items = []
    for sig in index["signatures"]:
        main = sig["sheets"][0]
        photos = photo_index[str(sig["id"])]["main"]
        items.append({
            "item_id": _item_id("main", sig["id"], 1),
            "kind": "folded_sheet",
            "signature": sig["id"],
            "photos": [{"side": "front",
                        "sha256": photos["front"]["sha256"],
                        "photo_path": photos["front"]["photo_path"]},
                       {"side": "back",
                        "sha256": photos["back"]["sha256"],
                        "photo_path": photos["back"]["photo_path"]}],
            "binding": {"folds": main["folds"],
                        "flip_axis": main["flip_axis"]},
        })
        for k, ins in enumerate(sig["inserts"], start=1):
            iphotos = photo_index[str(sig["id"])]["inserts"][k - 1]
            items.append({
                "item_id": _item_id("insert", sig["id"], k),
                "kind": "insert_leaf",
                "signature": sig["id"],
                "photos": [{"side": "front",
                            "sha256": iphotos["front"]["sha256"],
                            "photo_path": iphotos["front"]["photo_path"]},
                           {"side": "back",
                            "sha256": iphotos["back"]["sha256"],
                            "photo_path": iphotos["back"]["photo_path"]}],
                # binding position recorded from the delivered sheet's
                # index slot; the fold-reading below uses the *contract*.
                # the flip axis belongs here too: a per-signature flip
                # override re-folds the insert leaf as well
                "binding": {"after_leaf": ins["after_leaf"],
                            "flip_axis": ins["sheets"][0]["flip_axis"]},
            })
    return items


def collect_credential(output_index_path, contract, manifest,
                       approved_by_hash, photo_dir, witness_key,
                       witness_id, object_label, taken_at):
    """Re-photograph a delivered object and seal-read it into a credential.

    Parameters
    ----------
    output_index_path: output_index.json describing the delivered sheets
    contract:          binding contract the object is currently folded
                       under (drives the independent fold-reading)
    photo_dir:         independent photo position; photographs are copied
                       out of the shop's output tree into this directory,
                       so later changes to the output cannot rewrite history
    witness_key:       PEM private key of the witness on duty
    witness_id:        roster id of that witness
    object_label:      shelf label under which the object currently stands
    taken_at:          collection timestamp (UTC string)

    Returns the signed credential dict (with ``signature`` attached).
    """
    with open(output_index_path) as f:
        source_index = json.load(f)

    os.makedirs(photo_dir, exist_ok=True)
    local_index = {"contract": contract["id"],
                   "binding_direction": source_index["binding_direction"],
                   "reader_rotation": source_index["reader_rotation"],
                   "signatures": [], "pdf": None}
    photo_index = {}
    for sig in source_index["signatures"]:
        local_sig = {"id": sig["id"], "sheets": [], "inserts": []}
        photo_index[str(sig["id"])] = {"main": {}, "inserts": []}

        def shoot(sheet, sub):
            """Re-photograph both sides at the independent position."""
            entry = {}
            for side in ("front", "back"):
                src = sheet[side]
                name = "%s-sig%d-%s-%s.png" % (
                    object_label, sig["id"], sub, side)
                dst = os.path.join(photo_dir, name)
                with open(src, "rb") as f:
                    data = f.read()
                with open(dst, "wb") as f:
                    f.write(data)
                entry[side] = {"sha256": photo_digest(data),
                               "photo_path": os.path.abspath(dst)}
            return entry

        main = dict(sig["sheets"][0])
        main_photos = shoot(main, "main")
        photo_index[str(sig["id"])]["main"] = main_photos
        main["front"] = main_photos["front"]["photo_path"]
        main["back"] = main_photos["back"]["photo_path"]
        local_sig["sheets"].append(main)

        for k, ins in enumerate(sig["inserts"], start=1):
            local_ins = {"after_leaf": ins["after_leaf"], "sheets": []}
            ins_photos = shoot(ins["sheets"][0], "insert%02d" % k)
            photo_index[str(sig["id"])]["inserts"].append(ins_photos)
            sheet = dict(ins["sheets"][0])
            sheet["front"] = ins_photos["front"]["photo_path"]
            sheet["back"] = ins_photos["back"]["photo_path"]
            local_ins["sheets"].append(sheet)
            local_sig["inserts"].append(local_ins)
        local_index["signatures"].append(local_sig)

    local_index_path = os.path.join(photo_dir, "captured_index.json")
    with open(local_index_path, "w") as f:
        json.dump(local_index, f, indent=1)

    # independent fold-reading of the re-photographed object under the
    # current contract; raises if any pixel is not an approved page or
    # the contract cannot physically produce the delivered packet
    read_dir = os.path.join(photo_dir, "fold_reading")
    report = foldcheck.fold_and_read(
        local_index_path, contract, manifest, approved_by_hash, read_dir)
    with open(os.path.join(read_dir, "reading_order.json")) as f:
        reading = json.load(f)

    items = _bind_signature_items(photo_index, local_index)
    body = {
        "profile": CREDENTIAL_PROFILE,
        "object_label": object_label,
        "contract_id": contract["id"],
        "job": manifest["job"],
        "edition": manifest["edition"],
        "binding_direction": manifest["binding_direction"],
        "manifest_sha256": manifest_mod.manifest_sha256(
            manifest_mod.canonical_bytes(manifest)),
        "witness": witness_id,
        "taken_at": taken_at,
        "photo_position": os.path.abspath(photo_dir),
        "fold_report": {
            "positions_read": report["positions_read"],
            "order_matches_manifest": report["order_matches_manifest"],
            "approvals": report["approvals"],
        },
        "reading_order": reading["positions"],
        "items": items,
    }
    body["credential_id"] = hashlib.sha256(
        canonical_json(body)).hexdigest()[:16]
    signature = keys.sign(witness_key, canonical_json(body))
    body["signature"] = signature.hex()
    credential_path = os.path.join(photo_dir, "evidence_credential.json")
    with open(credential_path, "w") as f:
        json.dump(body, f, indent=1, ensure_ascii=False)
    return body


def verify_credential(credential, witness_pub_path):
    """Check the witness signature over the canonical credential body."""
    doc = dict(credential)
    sig_hex = doc.pop("signature")
    return keys.verify(witness_pub_path, canonical_json(doc),
                       bytes.fromhex(sig_hex))


def item_fingerprint(item):
    """Canonical digest of one physical item's photographs and binding slot.

    Only the photograph *bytes* and the binding position enter the digest:
    where a copy of a photograph happens to be stored (the independent
    photo position changes between collections) is not part of the item's
    identity."""
    return hashlib.sha256(canonical_json({
        "item_id": item["item_id"],
        "photos": [{"side": p["side"], "sha256": p["sha256"]}
                   for p in item["photos"]],
        "binding": item["binding"],
    })).hexdigest()


def fingerprint_map(credential):
    """{item_id: fingerprint} for a collected credential."""
    return {it["item_id"]: item_fingerprint(it)
            for it in credential["items"]}
