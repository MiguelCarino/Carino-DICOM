"""Helper for pacs/web/tests/emergency-shift.e2e.mjs. A stand-in primary PACS: answers C-ECHO and stores CT/SC, logging what arrives."""
import sys, json
from pynetdicom import AE, evt, AllStoragePresentationContexts
from pynetdicom.sop_class import Verification
port = int(sys.argv[1]); log = sys.argv[2]
def on_store(event):
    ds = event.dataset
    with open(log, "a") as f:
        f.write(json.dumps({"sop": str(ds.SOPInstanceUID), "acc": str(ds.get("AccessionNumber", "")),
                            "pid": str(ds.get("PatientID", ""))}) + "\n")
    return 0x0000
ae = AE(ae_title="PRIMARY")
ae.supported_contexts = AllStoragePresentationContexts
ae.add_supported_context(Verification)
ae.start_server(("127.0.0.1", port), block=True, evt_handlers=[(evt.EVT_C_STORE, on_store)])
