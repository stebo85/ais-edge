"""Exercise real nested resources and identify checksum-disabled completion gaps."""
import hashlib,json,os,tempfile,uuid,urllib.parse
from pathlib import Path
import requests,xnat
from fileformats.generic import Directory
from xnat_ingest.model.session import ImagingSession
from xnat_ingest.helpers.remotes import get_xnat_resource,get_xnat_checksums

host=os.environ['XNAT_HOST']; project_id='upstream_resource_test_'+uuid.uuid4().hex[:8]; project_uri='/data/projects/'+project_id
response=requests.post(host+'/data/JSESSION',auth=(os.environ['XNAT_USER'],os.environ['XNAT_PASS']),timeout=30,allow_redirects=False);response.raise_for_status(); token=response.text.strip()
report={}
try:
    with xnat.connect(host,jsession=token) as connection:
        created=False
        try:
            connection.put(project_uri+'?accessibility=private&name='+project_id);created=True
            project=connection.projects[project_id]
            subject=connection.classes.SubjectData(parent=project,label='synthetic-phantom')
            session=connection.classes.MrSessionData(parent=subject,label='upstream-resource-validation')
            with tempfile.TemporaryDirectory() as directory:
                root=Path(directory)/'data'; root.mkdir()
                payloads={'flat.bin':b'original flat data'*20,'nested/leaf.bin':b'original nested data'*20,'other/leaf.bin':b'other leaf, same basename'*20,'nested space/a b.bin':b'space-containing path'*20}
                for name,data in payloads.items():
                    path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
                staged=ImagingSession(uid='synthetic-resource',project_id=project_id,subject_id='synthetic-phantom',session_id='validation')
                staged.add_resource('1','synthetic-raw','DATA',Directory(root))
                resource=staged.scans['1'].resources['DATA']; expected=dict(resource.checksums)
                remote,only=get_xnat_resource(resource,session);assert only is None
                for name in expected: remote.upload(str(resource.fileset.parent/name),name)
                assert set(get_xnat_checksums(remote))==set(expected)
                def download(name):
                    response=connection.get(remote.uri+'/files/'+urllib.parse.quote(name,safe='/'));response.raise_for_status();return response.content
                for name in expected:
                    assert hashlib.md5(download(name)).hexdigest()==expected[name]
                report['nested_paths_downloads']='passed: duplicate basenames and spaces preserved'
                assert get_xnat_resource(resource,session)==(None,None)
                report['repeat_import']='passed: completed resource skipped'
                missing=next(name for name in expected if name.endswith('other/leaf.bin'))
                connection.delete(remote.uri+'/files/'+urllib.parse.quote(missing,safe='/'))
                repaired,only=get_xnat_resource(resource,session)
                assert repaired is not None and only=={missing}
                repaired.upload(str(resource.fileset.parent/missing),missing)
                assert hashlib.md5(download(missing)).hexdigest()==expected[missing]
                report['missing_file_resume']='passed: selected only the missing file'
                target=next(name for name in expected if name.endswith('nested/leaf.bin'))
                short=Path(directory)/'short.bin';short.write_bytes(b'X')
                remote.upload(str(short),target,overwrite=True)
                assert download(target)==b'X'
                rows=connection.get(remote.uri+'/files?format=json').json()['ResultSet']['Result']
                report['checksum_digests_available']=all(bool(row.get('digest')) for row in rows)
                try:
                    decision,only=get_xnat_resource(resource,session)
                    report['truncated_file_detected']=decision is not None
                    report['truncated_file_decision']='returned for repair' if decision is not None else 'incorrectly skipped as complete'
                except Exception as error:
                    report['truncated_file_detected']=True
                    report['truncated_file_decision']='refused with '+type(error).__name__
                finally:
                    remote.upload(str(resource.fileset.parent/target),target,overwrite=True)
                for name in expected: assert hashlib.md5(download(name)).hexdigest()==expected[name]
                print('RESULT '+json.dumps(report,sort_keys=True),flush=True)
                assert report['truncated_file_detected'], 'Upstream skipped a truncated synthetic file as complete while checksums were unavailable'
        finally:
            if created:
                assert project_id.startswith('upstream_resource_test_');connection.delete(project_uri+'?removeFiles=true')
                print('Removed private synthetic resource canary project',flush=True)
finally:
    requests.delete(host+'/data/JSESSION',cookies={'JSESSIONID':token},timeout=30)
