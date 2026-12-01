"""Two actual Node workers with a synthetic observer; no Matrix credentials or browser."""
import concurrent.futures, contextlib, hashlib, json, os, pathlib, shutil, socket, subprocess, time
import pytest, requests
ROOT=pathlib.Path(__file__).resolve().parents[1]

def wait(fn):
    for _ in range(250):
        try:
            v=fn()
            if v:return v
        except (requests.ConnectionError,FileNotFoundError):pass
        time.sleep(.04)
    raise AssertionError('timeout')

def test_two_worker_media(tmp_path):
    if not all(shutil.which(v) for v in ('ffmpeg','ffprobe','node')):pytest.skip('node + ffmpeg required')
    obs=tmp_path/'fixture.cjs';obs.write_text('''const fs=require('fs'),e=process.env;
const p=require('child_process').spawn('ffmpeg',['-nostdin','-loglevel','error','-re','-f','lavfi','-i','color=c='+e.COLOR+':s=96x64:r=10','-f','lavfi','-i','sine=frequency='+e.TONE,'-c:v','mpeg4','-c:a','aac','-threads','1',e.OUT_FILE]);
process.on('SIGINT',()=>p.kill('SIGINT'));p.on('exit',c=>process.exit(c===255?0:c||0));''')
    with contextlib.ExitStack() as cleanup:
        urls=[];dirs=[];jobs=[];rooms=['!A:example.org','!B:example.org']; hdr={'X-Recorder-Token':'fixture'}
        for i,room in enumerate(rooms):
            with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
            url=f'http://127.0.0.1:{port}';urls.append(url);dirs.append(tmp_path/('room-'+hashlib.sha256(room.encode()).hexdigest()))
            proc=subprocess.Popen(['node',str(ROOT/'src/recorder/server.js')],env=dict(os.environ,PORT=str(port),RECORDER_TOKEN='fixture',RECORDER_PASSWORD='fixture',RECORDER_USER=str(i),OBSERVER_JS=str(obs),OUTPUT_DIR=str(tmp_path),COLOR=['red','blue'][i],TONE=str(440*(i+1))),start_new_session=True)
            import signal
            def finish(p):
                try:os.killpg(p.pid,signal.SIGKILL)
                except ProcessLookupError:pass
                p.wait()
            cleanup.callback(finish,proc);wait(lambda: requests.get(url+'/health',timeout=1).ok)
        def post(i,action,body):return requests.post(urls[i]+'/'+action,headers=hdr,json=body,timeout=3)
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            for r in ex.map(lambda i:post(i,'start',{'roomId':rooms[i]}),range(2)):
                assert r.status_code==202;jobs.append(r.json()['file'])
        for i in range(2):wait(lambda:(dirs[i]/jobs[i]).stat().st_size>0)
        time.sleep(1)
        for i in range(2):
            if i:assert requests.get(urls[i]+'/health',timeout=2).json()['busy']
            assert post(i,'stop',{'roomId':rooms[1-i],'file':jobs[i]}).status_code==409
            assert post(i,'stop',{'roomId':rooms[i],'file':jobs[i]}).status_code==202
            wait(lambda:(dirs[i]/(jobs[i]+'.ready')).exists())
        assert (dirs[0]/jobs[0]).read_bytes()!=(dirs[1]/jobs[1]).read_bytes()
