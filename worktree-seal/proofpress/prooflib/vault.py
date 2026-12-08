"""Warehouse disposition: seal, quarantine and shift hand-over （仓房处置）.

This module is deliberately separate from :mod:`prooflib.evidence`.
Collection can only produce evidence; only the warehouse can actually
*seal* or *quarantine* a physical object, and only when all three hold
at once:

1. the evidence credential carries a valid witness signature,
2. that witness is currently on duty (an independent shift roster;
   deactivated witnesses keep their public key for old records but can
   no longer back a new disposition),
3. the physical object is still in place -- every photograph named by
   the credential is re-hashed at its independent photo position and
   the bytes still match the credential.

A seal is bound to *items*, not to labels: every folded sheet and
insert leaf carries a fingerprint of its own photographs and binding
slot.  Re-sticking a label on a different object therefore fails
presence verification, and when a legitimately re-folded object comes
in, an old seal only continues to cover the items whose fingerprints
still match.  Items whose binding moved are quarantined pending fresh
evidence; they can never be "re-sealed" by relabelling.

Every disposition (seal / quarantine) is canonicalized and signed with
the warehouse's own Ed25519 key and appended to a JSONL ledger, so the
next shift can re-check the whole chain with public keys alone -- no
witness needs to stay on duty for queries.
"""

import json
import os
import tempfile

from . import evidence, keys

LEDGER = "seal_ledger.jsonl"


class SealError(Exception):
    """A disposition precondition failed; no state is changed."""


class Warehouse:
    def __init__(self, vault_dir, vault_priv, vault_pub):
        self.dir = vault_dir
        self.priv = vault_priv
        self.pub = vault_pub
        os.makedirs(vault_dir, exist_ok=True)
        roster_path = os.path.join(vault_dir, "witness_roster.json")
        self.roster_path = roster_path
        if os.path.exists(roster_path):
            with open(roster_path) as f:
                self.roster = json.load(f)
        else:
            self.roster = {}
        self.ledger_path = os.path.join(vault_dir, LEDGER)

    # ------------------------------------------------------- witness roster
    def enroll_witness(self, witness_id, pub_path, on_duty=True):
        """Register a witness's public half and current shift status."""
        with open(pub_path, "rb") as f:
            pub_bytes = f.read()
        self.roster[witness_id] = {"pub_pem": pub_bytes.decode("utf-8"),
                                   "on_duty": bool(on_duty)}
        self._save_roster()

    def set_on_duty(self, witness_id, on_duty):
        """End a shift: the witness's past records stay verifiable, but the
        witness can no longer back any new disposition."""
        if witness_id not in self.roster:
            raise SealError("unknown witness %r" % witness_id)
        self.roster[witness_id]["on_duty"] = bool(on_duty)
        self._save_roster()

    def _save_roster(self):
        tmp = self.roster_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.roster, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.roster_path)

    def _witness_public_key(self, witness_id):
        entry = self.roster.get(witness_id)
        if entry is None:
            raise SealError("witness %r is not registered" % witness_id)
        if not entry["on_duty"]:
            raise SealError("witness %r is off duty; cannot back a new "
                            "disposition" % witness_id)
        # the roster stores the public half; expose it to the openssl CLI
        # via a short-lived temp file, never as a persistent warehouse file
        tf = tempfile.NamedTemporaryFile(
            "w", suffix=".pub", delete=False, dir=self.dir)
        tf.write(entry["pub_pem"])
        tf.close()
        return tf.name

    # ------------------------------------------------------------- presence
    def _check_presence(self, credential):
        """The object is still in place iff every captured photograph still
        hashes to exactly what the credential records.  A relabelled or
        swapped object fails here before anything is sealed."""
        missing, changed = [], []
        for item in credential["items"]:
            for photo in item["photos"]:
                path = photo["photo_path"]
                if not os.path.exists(path):
                    missing.append(path)
                elif evidence.photo_digest(
                        open(path, "rb").read()) != photo["sha256"]:
                    changed.append(path)
        if missing or changed:
            raise SealError(
                "object no longer in place (missing=%d, bytes-changed=%d); "
                "a new label cannot repair a swapped object"
                % (len(missing), len(changed)))

    def _admit(self, credential):
        """The three warehouse preconditions for any disposition."""
        if credential.get("profile") != evidence.CREDENTIAL_PROFILE:
            raise SealError("not a sealed-evidence credential")
        key_path = self._witness_public_key(credential["witness"])
        try:
            if not evidence.verify_credential(credential, key_path):
                raise SealError("credential signature does not verify")
        finally:
            os.unlink(key_path)
        self._check_presence(credential)

    # -------------------------------------------------------------- ledger
    def _append(self, record):
        body = {k: v for k, v in record.items() if k != "signature"}
        sig = keys.sign(self.priv, evidence.canonical_json(body))
        record = dict(body)
        record["signature"] = sig.hex()
        with open(self.ledger_path, "a") as f:
            f.write(json.dumps(record, ensure_ascii=False,
                               sort_keys=True) + "\n")
        return record

    def read_ledger(self):
        """Parse the ledger, rejecting any record the warehouse key does
        not validate.  Works without any witness being on duty."""
        records = []
        if not os.path.exists(self.ledger_path):
            return records
        with open(self.ledger_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                sig = bytes.fromhex(record.pop("signature"))
                if not keys.verify(self.pub,
                                   evidence.canonical_json(record), sig):
                    raise SealError("ledger record fails warehouse "
                                    "signature verification")
                records.append(record)
        return records

    # ------------------------------------------------------- dispositions
    def seal(self, credential, note=""):
        """Seal a fully compliant object （先封一件合规样）."""
        self._admit(credential)
        if not credential["fold_report"]["order_matches_manifest"]:
            raise SealError(
                "fold reading does not match the signed approval; refuse "
                "to seal a non-compliant object (use quarantine instead)")
        record = self._append({
            "action": "seal",
            "credential_id": credential["credential_id"],
            "object_label": credential["object_label"],
            "contract_id": credential["contract_id"],
            "witness": credential["witness"],
            "taken_at": credential["taken_at"],
            "items": evidence.fingerprint_map(credential),
            "note": note,
        })
        return record

    def quarantine(self, credential, reason, affected_items=None,
                   note=""):
        """Hold an object (or part of it) for inspection （扣检）."""
        self._admit(credential)
        fp = evidence.fingerprint_map(credential)
        if affected_items is None:
            affected_items = sorted(fp)
        unknown = sorted(set(affected_items) - set(fp))
        if unknown:
            raise SealError("quarantine names unknown items: %s" % unknown)
        record = self._append({
            "action": "quarantine",
            "credential_id": credential["credential_id"],
            "object_label": credential["object_label"],
            "contract_id": credential["contract_id"],
            "witness": credential["witness"],
            "taken_at": credential["taken_at"],
            "reason": reason,
            "affected_items": sorted(affected_items),
            "items": fp,
            "note": note,
        })
        return record

    def accept_refold(self, old_label, new_credential, note=""):
        """Dispose of a legitimately re-folded object against an old seal.

        The old seal continues to cover exactly the items whose photos and
        binding slots are unchanged; every moved item is quarantined with
        a pointer at the re-fold that displaced it.  Items absent from the
        new credential cannot be re-judged and keep their old state.
        """
        self._admit(new_credential)
        old = self._active_seal(old_label)
        old_items = old["items"]
        new_items = evidence.fingerprint_map(new_credential)
        carried, displaced = [], []
        for item_id, fp in new_items.items():
            if old_items.get(item_id) == fp:
                carried.append(item_id)
            else:
                displaced.append(item_id)
        if not displaced:
            raise SealError(
                "no item was affected by the re-fold; accept_refold is "
                "not the right disposition")
        record = self._append({
            "action": "refold_disposition",
            "credential_id": new_credential["credential_id"],
            "object_label": new_credential["object_label"],
            "prior_seal_credential": old["credential_id"],
            "contract_id": new_credential["contract_id"],
            "witness": new_credential["witness"],
            "taken_at": new_credential["taken_at"],
            "seal_carried_items": sorted(carried),
            "quarantined_items": sorted(displaced),
            "items": new_items,
            "note": note,
        })
        return record

    def _active_seal(self, label):
        """Latest seal record on a label, provided nothing later displaced
        any of its items through a re-fold disposition."""
        seal = None
        displaced = set()
        for rec in self.read_ledger():
            if rec["action"] == "seal" and rec["object_label"] == label:
                seal = rec
            elif rec["action"] == "refold_disposition" \
                    and rec.get("prior_seal_credential") == (
                        seal or {}).get("credential_id"):
                displaced.update(rec["quarantined_items"])
        if seal is None:
            raise SealError("no existing seal for label %r" % label)
        live = {k: v for k, v in seal["items"].items()
                if k not in displaced}
        if not live:
            raise SealError("the old seal on %r no longer covers any item"
                            % label)
        record = dict(seal)
        record["items"] = live
        return record

    # ------------------------------------------------------- next-shift view
    def status(self, label):
        """Per-item state another shift can rely on, no witness needed."""
        state = {}
        for rec in self.read_ledger():
            if rec["action"] == "seal" and rec["object_label"] == label:
                for item_id in rec["items"]:
                    state[item_id] = {"state": "sealed",
                                      "credential_id": rec["credential_id"]}
            elif rec["action"] == "quarantine" \
                    and rec["object_label"] == label:
                for item_id in rec["affected_items"]:
                    state[item_id] = {"state": "quarantined",
                                      "credential_id": rec["credential_id"],
                                      "reason": rec["reason"]}
            elif rec["action"] == "refold_disposition" \
                    and rec["object_label"] == label:
                for item_id in rec["seal_carried_items"]:
                    state[item_id] = {
                        "state": "sealed",
                        "credential_id": rec["prior_seal_credential"]}
                for item_id in rec["quarantined_items"]:
                    state[item_id] = {
                        "state": "quarantined",
                        "credential_id": rec["credential_id"],
                        "reason": "legitimate re-fold changed this item's "
                                  "binding; fresh evidence required"}
        return state

    def pending_items(self, label):
        """Item ids the next shift must still resolve (held for check)."""
        return sorted(i for i, s in self.status(label).items()
                      if s["state"] == "quarantined")
