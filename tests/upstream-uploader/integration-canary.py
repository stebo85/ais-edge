"""Private, synthetic native uploader canary; always delete its own test project."""
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import uuid
import xnat
import requests
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid
from xnat_ingest.helpers.remotes import get_xnat_resource, get_xnat_checksums

from fileformats.medimage import DicomSeries
from fileformats.generic import Directory
from xnat_ingest.model.session import ImagingSession
project_id='upstream_dicom_test_'+uuid.uuid4().hex[:10]
project_uri='/data/projects/'+project_id
cases=[
    ('1.2.840.10008.5.1.4.1.1.66','MR','OtherDicomScanData','secondary'),
    ('1.2.840.10008.5.1.4.1.1.4.3','MR','MrScanData','secondary'),
    ('1.2.840.10008.5.1.4.1.1.4','MR','MrScanData','DICOM'),
    ('1.2.840.10008.5.1.4.1.1.4.1','MR','MrScanData','DICOM'),
    ('1.2.840.10008.5.1.4.1.1.11.3','PR','OtherDicomScanData','secondary'),
    ('1.2.840.10008.5.1.4.1.1.4.2','MR','OtherDicomScanData','secondary'),
    ('1.2.840.10008.5.1.4.1.1.7.3','MR','OtherDicomScanData','secondary'),
]
response=requests.post(os.environ['XNAT_HOST']+'/data/JSESSION',auth=(os.environ['XNAT_USER'],os.environ['XNAT_PASS']),timeout=30,allow_redirects=False)
response.raise_for_status()
jsession=response.text.strip()
try:
    with xnat.connect(os.environ['XNAT_HOST'],jsession=jsession) as connection:
        created=False
        try:
            connection.put(project_uri+'?accessibility=private&name='+project_id)
            created=True
            project=connection.projects[project_id]
            subject=connection.classes.SubjectData(parent=project,label='synthetic-phantom')
            session=connection.classes.MrSessionData(parent=subject,label='upstream-dicom-validation')
            staged=ImagingSession(uid=generate_uid(),project_id=project_id,subject_id='synthetic-phantom',session_id='validation')
            with tempfile.TemporaryDirectory() as directory:
                for index,(sop,modality,expected,label) in enumerate(cases,1):
                    sid=str(index); local=Path(directory)/(sid+'.dcm'); instance=generate_uid()
                    meta=FileMetaDataset(); meta.TransferSyntaxUID=ExplicitVRLittleEndian; meta.MediaStorageSOPClassUID=sop; meta.MediaStorageSOPInstanceUID=instance
                    ds=FileDataset(str(local),{},file_meta=meta,preamble=b'\0'*128)
                    ds.is_little_endian=True; ds.is_implicit_VR=False
                    ds.SOPClassUID=sop; ds.SOPInstanceUID=instance; ds.Modality=modality
                    ds.PatientID='SYNTHETIC_NATIVE_VALIDATION'; ds.PatientName='SYNTHETIC^PHANTOM'
                    ds.StudyInstanceUID=generate_uid(); ds.SeriesInstanceUID=generate_uid(); ds.SeriesNumber=index; ds.InstanceNumber=1
                    ds.save_as(str(local),write_like_original=False)
                    staged.add_resource(sid,'synthetic-'+sid,'DICOM',DicomSeries([local]))
                    resource=staged.scans[sid].resources['DICOM']
                    remote,only_files=get_xnat_resource(resource,session)
                    assert only_files is None
                    remote.upload(str(local),local.name)
                    session.clearcache()
                    scan=session.scans[sid]
                    assert isinstance(scan,getattr(connection.classes,expected))
                    assert sorted(r.label for r in scan.resources.values())==[label]
                    resource_uri=scan.resources[label].uri
                    with connection.get(resource_uri+'/files/'+local.name) as response:
                        response.raise_for_status(); downloaded=response.content
                    assert hashlib.sha256(downloaded).digest()==hashlib.sha256(local.read_bytes()).digest()
                    assert set(resource.checksums)==set(get_xnat_checksums(scan.resources[label]))
                    assert get_xnat_resource(resource,session) == (None,None)
                    session.clearcache()
                    assert sorted(r.label for r in session.scans[sid].resources.values())==[label]
                    print('PASS',sop,expected,label,'download SHA-256 and repeat import',flush=True)
            print('PASS all seven upstream factory cases against XNAT',flush=True)
        finally:
            if created:
                assert project_id.startswith('upstream_dicom_test_')
                connection.delete(project_uri+'?removeFiles=true')
                print('Removed private synthetic canary project',flush=True)

finally:
    requests.delete(os.environ['XNAT_HOST']+'/data/JSESSION',cookies={'JSESSIONID':jsession},timeout=30)
