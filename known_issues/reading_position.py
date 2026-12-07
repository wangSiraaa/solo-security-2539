"""Check how two legitimate physical contracts read one synthetic print run."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from proofpress.prooflib.foldcheck import fold_and_read
from proofpress.prooflib.image import normalized_hash
from proofpress.prooflib.receive import extract_proof, match_pages


def check_position():
    sample = Path("proofpress/demo/out")
    imposed = sample / "shopA/out/01-ed2-via-gatewayA"
    manifests, _, images = extract_proof(sample / "sender/outbox/job-117-ed2.eml")
    _, manifest = manifests[0]
    approved = {
        normalized_hash(image): image for image in match_pages(manifest, images).values()
    }
    contract = json.loads((sample / "shopA/contracts/A.json").read_text())
    relaid = deepcopy(contract)
    relaid["id"] = "physical-proof-another-position"
    relaid["inserts"][0]["after_leaf"] = 3
    index = json.loads((imposed / "output_index.json").read_text())
    for signature in index["signatures"]:
        for package in [signature, *signature["inserts"]]:
            for sheet in package["sheets"]:
                for side in ("front", "back"):
                    sheet[side] = str(imposed / Path(sheet[side]).name)

    with TemporaryDirectory(prefix="physical-proof-") as location:
        root = Path(location)
        local_index = root / "sheets.json"
        local_index.write_text(json.dumps(index))
        ordinary = fold_and_read(local_index, contract, manifest, approved, root / "approved")
        changed = fold_and_read(local_index, relaid, manifest, approved, root / "relaid")
        assert ordinary["positions_read"] == changed["positions_read"] == 18
        assert ordinary["order_matches_manifest"], "Ordinary signed position must still match."
        print("Control: all 18 physical positions under the signed contract agree.")
        assert not changed["order_matches_manifest"], (
            "READING_POSITION_UNCHANGED: moving the insert must change the reading proof"
        )


if __name__ == "__main__":
    check_position()
