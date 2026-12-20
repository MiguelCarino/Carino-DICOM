"""Helper for pacs/web/tests/emergency-shift.e2e.mjs. A stand-in CT console: `find <port> <aet>` asks the worklist; `store <port> <json item>` sends a study."""
import sys, json, time
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import generate_uid, ExplicitVRLittleEndian, CTImageStorage
from pynetdicom import AE
from pynetdicom.sop_class import ModalityWorklistInformationFind
cmd, port, aet = sys.argv[1], int(sys.argv[2]), sys.argv[3]
if cmd == "find":
    ae = AE(ae_title=aet); ae.add_requested_context(ModalityWorklistInformationFind)
    q = Dataset(); q.PatientName = ""; q.PatientID = ""; q.AccessionNumber = ""; q.StudyInstanceUID = ""
    q.PatientBirthDate = ""; q.PatientSex = ""; q.RequestedProcedureDescription = ""
    sps = Dataset(); sps.Modality = "CT"; sps.ScheduledStationAETitle = aet
    sps.ScheduledProcedureStepStartDate = ""; sps.ScheduledProcedureStepDescription = ""
    q.ScheduledProcedureStepSequence = [sps]
    t0 = time.time(); a = ae.associate("127.0.0.1", port, ae_title="CARINOMWL"); out = []
    if not a.is_established: print(json.dumps({"error": "association refused"})); sys.exit(1)
    for st, ds in a.send_c_find(q, ModalityWorklistInformationFind):
        if st and st.Status in (0xFF00, 0xFF01) and ds is not None:
            out.append({"name": str(ds.PatientName), "pid": str(ds.PatientID), "acc": str(ds.AccessionNumber),
                        "study": str(ds.StudyInstanceUID), "desc": str(ds.get("RequestedProcedureDescription", "")),
                        "station": str(ds.ScheduledProcedureStepSequence[0].get("ScheduledStationAETitle", ""))})
    a.release(); print(json.dumps({"items": out, "ms": round((time.time() - t0) * 1000)}))
else:
    item = json.loads(sys.argv[4]); n = int(sys.argv[5]) if len(sys.argv) > 5 else 3
    ae = AE(ae_title=aet); ae.add_requested_context(CTImageStorage, ExplicitVRLittleEndian)
    a = ae.associate("127.0.0.1", port, ae_title=sys.argv[6] if len(sys.argv) > 6 else "CARINODICOM")
    if not a.is_established: print(json.dumps({"error": "association refused"})); sys.exit(1)
    series = generate_uid(); res = []
    for i in range(n):
        ds = Dataset(); ds.file_meta = FileMetaDataset(); ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
        ds.SOPClassUID = CTImageStorage; ds.SOPInstanceUID = generate_uid(); ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
        ds.PatientName = item["name"]; ds.PatientID = item["pid"]; ds.AccessionNumber = item["acc"]
        ds.StudyInstanceUID = item["study"]; ds.SeriesInstanceUID = series; ds.Modality = "CT"
        ds.StudyDate = time.strftime("%Y%m%d"); ds.StudyTime = time.strftime("%H%M%S"); ds.InstanceNumber = i + 1
        ds.StudyDescription = item.get("desc", ""); ds.SeriesNumber = 1
        ds.Rows = 64; ds.Columns = 64; ds.BitsAllocated = 16; ds.BitsStored = 12; ds.HighBit = 11
        ds.PixelRepresentation = 0; ds.SamplesPerPixel = 1; ds.PhotometricInterpretation = "MONOCHROME2"
        ds.PixelData = bytes(64 * 64 * 2)
        st = a.send_c_store(ds); res.append(hex(st.Status) if st else "none")
    a.release(); print(json.dumps({"sent": res}))
