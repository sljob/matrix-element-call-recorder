import concurrent.futures, importlib.util, pathlib, threading
import yaml
import answers, plan, stack

def test_compose_three(stack_fake,write_answers,tmp_path):
    a=answers.Answers.load(write_answers(f'DOMAIN=test.example\nPLUGIN_DIR={tmp_path}/p\nINSTALL_PROFILE=full\nRECORDER_PROFILE_MODE=new\nRECORDER_BOT_USERS=a,b,c\nRECORDER_BOT_COUNT=3\nRECORDER_BOT_PASSWORDS=secretA,secretB,secretC\n'))
    p=plan.build(a,False); assert not p.blocked,p.blocked
    text=stack.render(a,p,p['images']); services=yaml.safe_load(text)['services']; urls=[];profiles=[]
    for j in range(3):
        w=services['rec-worker-%s'%(j+1)];env=w['environment'];port=str(8788+j)
        assert env['PORT']==port and env['DISPLAY']==':'+str(99+j) and env['RECORDER_USER']=='abc'[j]
        assert w['network_mode']=='host';urls.append('http://'+env['WORKER_BIND']+':'+port)
        profiles.extend(v for v in w['volumes'] if v.endswith(':/profile'))
    assert len(set(profiles))==3 and services['rec-controller']['environment']['RECORDER_URLS']==','.join(urls)
    assert 'secretA' not in text
    stack.write_secrets(a,p);token=pathlib.Path(p['secrets_dir'],'recorder.token');first=token.read_bytes();stack.write_secrets(a,p);assert first==token.read_bytes() and len(first)==64 and token.stat().st_mode & 0o777==0o600

def test_concurrent_rooms(tmp_path,monkeypatch):
    file=pathlib.Path(__file__).resolve().parents[1]/'src/controller/app.py'; spec=importlib.util.spec_from_file_location('rc_controller',file);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    m.STATE_FILE=str(tmp_path/'state');m._jobs={};m.RECORDER_URLS=['w1','w2'];jobs={};barrier=threading.Barrier(2)
    def req(action,room):
        with m.app.test_client() as client: return client.post('/api/record/'+action,json={'roomId':room}).status_code
    assert req('start','A')==401
    m.identify=lambda:('@test:example',200)
    m.authorize=lambda room,idx=0:(('@test:example',(True,100)),200)
    m.worker_health=lambda url:{'busy':url in jobs}
    def worker(url,path,payload):
        if path=='/start':
            assert url not in jobs;jobs[url]=payload['roomId'];return 202,{'file':jobs[url]+'.mp4'}
        assert payload=={'roomId':jobs[url],'file':jobs[url]+'.mp4'};del jobs[url];return 202,{}
    m.worker_post=worker
    def start(room): barrier.wait(timeout=5);return req('start',room)
    with concurrent.futures.ThreadPoolExecutor(2) as pool: assert list(pool.map(start,['A','B']))==[202,202]
    assert set(jobs.values())=={'A','B'} and req('start','C')==503 and req('stop','A')==202 and list(jobs.values())==['B']


def test_invalid_pool_endpoint_is_blocker(stack_fake,write_answers,tmp_path):
    for endpoint in ['http://172.21.0.1:bad', 'http://172.21.0.1:8788/start',
                     'http://0.0.0.0:8788', 'http://user:pass@172.21.0.1:8788']:
        a = answers.Answers.load(write_answers(f'PLUGIN_DIR={tmp_path}/p\nINSTALL_PROFILE=full\nRECORDER_URL={endpoint}\n'))
        assert any(i['code']=='POOL' for i in plan.build(a,False).blocked)


def test_aliased_profiles_block_install(stack_fake,write_answers,tmp_path):
    first=tmp_path/'profile';first.mkdir();alias=tmp_path/'second';alias.symlink_to(first)
    a=answers.Answers.load(write_answers(f'PLUGIN_DIR={tmp_path}/p\nINSTALL_PROFILE=full\nRECORDER_PROFILE_MODE=new\nRECORDER_BOT_COUNT=2\nRECORDER_BOT_USERS=a,b\nRECORDER_BOT_PASSWORDS=x,y\nRECORDER_BOT_PROFILE_DIR={first}\nWORKER_2_PROFILE_DIR={alias}\n'))
    assert any(i['code']=='PROFILE' for i in plan.build(a,False).blocked)
