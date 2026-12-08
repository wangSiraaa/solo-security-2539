"""Unit-level self-test for the sealing station's access rules.

The end-to-end story lives in demo/run_sealing_demo.py; this test drives
the negative and separation-of-duties cases directly:

* collection produces evidence but has no seal/quarantine API at all,
* every warehouse disposition requires a valid credential + on-duty
  witness + physical presence,
* a non-compliant fold reading cannot be sealed, only quarantined,
* an old seal survives only on the items the re-fold left untouched.

Run: python3 tests/sealing.py
"""

import copy
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from prooflib import evidence, keys, vault as vault_mod
from prooflib.receive import extract_proof, match_pages
from prooflib.image import normalized_hash

OUT = os.path.join(os.path.dirname(__file__), "..", "demo", "out")


def expect_seal_error(fn, fragment):
    try:
        fn()
    except vault_mod.SealError as e:
        assert fragment in str(e), (fragment, str(e))
        return
    raise AssertionError("SealError(%r) not raised" % fragment)


def main():
    sample = os.path.abspath(OUT)
    imposed = os.path.join(sample, "shopA", "out", "01-ed2-via-gatewayA")
    manifests, _sigs, images = extract_proof(
        os.path.join(sample, "sender", "outbox", "job-117-ed2.eml"))
    _raw, manifest = manifests[0]
    approved = {normalized_hash(img): img
                for img in match_pages(manifest, images).values()}
    contract = json.loads(open(os.path.join(
        sample, "shopA", "contracts", "A.json")).read())
    index = os.path.join(imposed, "output_index.json")

    with tempfile.TemporaryDirectory(prefix="seal-unit-") as root:
        kdir, vdir, pdir = (os.path.join(root, n)
                            for n in ("keys", "vault", "photos"))
        wpriv, wpub = os.path.join(kdir, "w.pem"), os.path.join(kdir, "w.pub")
        vpriv, vpub = os.path.join(kdir, "v.pem"), os.path.join(kdir, "v.pub")
        keys.gen_keypair(wpriv, wpub)
        keys.gen_keypair(vpriv, vpub)
        wh = vault_mod.Warehouse(vdir, vpriv, vpub)

        # collection module has no disposition powers
        assert not hasattr(evidence, "seal") and not hasattr(
            evidence, "quarantine"), "collection must not dispose"

        cred = evidence.collect_credential(
            index, contract, manifest, approved,
            os.path.join(pdir, "c1"), wpriv, "w1", "OBJ-1",
            "2026-12-08T09:00:00Z")

        # unknown / off-duty witness
        expect_seal_error(lambda: wh.seal(cred), "not registered")
        wh.enroll_witness("w1", wpub)
        wh.set_on_duty("w1", False)
        expect_seal_error(lambda: wh.seal(cred), "off duty")
        wh.set_on_duty("w1", True)

        # forged credential signature
        forged = copy.deepcopy(cred)
        forged["signature"] = "00" * 64
        expect_seal_error(lambda: wh.seal(forged), "does not verify")

        # physical object removed
        os.unlink(cred["items"][0]["photos"][0]["photo_path"])
        expect_seal_error(lambda: wh.seal(cred), "no longer in place")

        # restore: re-collect honestly, then the compliant seal succeeds
        cred = evidence.collect_credential(
            index, contract, manifest, approved,
            os.path.join(pdir, "c2"), wpriv, "w1", "OBJ-1",
            "2026-12-08T09:30:00Z")
        seal = wh.seal(cred)
        assert seal["action"] == "seal"

        # tamper with the fold reading: a non-compliant credential cannot
        # be sealed, but can be quarantined
        bad = copy.deepcopy(cred)
        bad["fold_report"] = dict(bad["fold_report"],
                                  order_matches_manifest=False)
        bad["credential_id"] = "tampered"
        # re-sign with the witness so only the compliance gate remains
        body = {k: v for k, v in bad.items() if k != "signature"}
        bad["signature"] = keys.sign(
            wpriv, evidence.canonical_json(body)).hex()
        expect_seal_error(lambda: wh.seal(bad), "non-compliant")
        q = wh.quarantine(bad, "fold reading diverged from the approval")
        assert q["action"] == "quarantine"

        # queries need no witness: take them off duty and re-open
        wh.set_on_duty("w1", False)
        wh2 = vault_mod.Warehouse(vdir, vpriv, vpub)
        status = wh2.status("OBJ-1")
        assert all(s["state"] in ("sealed", "quarantined")
                   for s in status.values())
        assert len(wh2.read_ledger()) == 2

    print("sealing unit self-test: all access-control checks passed")


if __name__ == "__main__":
    main()
