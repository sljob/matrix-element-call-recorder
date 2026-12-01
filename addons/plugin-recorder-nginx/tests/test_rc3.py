import json
import pytest
import answers, accounts


def test_file_mapping(tmp_path,write_answers):
    value=' with , # ${DOMAIN} \\ $HOME '
    f=tmp_path/'key';f.write_text(value+'\n');f.chmod(0o600)
    a=answers.Answers.load(write_answers(f'DOMAIN=test.org\nROOT={tmp_path}\nRECORDER_BOT_PASSWORD_FILES=${{ROOT}}/key\n'))
    assert a.passwords()==[value]
    f.chmod(0o644)
    with pytest.raises(answers.AnswersError): a.passwords()
    a['RECORDER_BOT_PASSWORDS']='other'
    with pytest.raises(answers.AnswersError): a.passwords()


def test_literal_password(write_answers):
    a=answers.Answers.load(write_answers('DOMAIN=test.org\nRECORDER_BOT_PASSWORDS_JSON=\'["p,$DOMAIN"]\'\n'))
    assert a.passwords()==['p,$DOMAIN']

@pytest.mark.parametrize('http,body',[(429,{}),(403,{'errcode':'M_FORBIDDEN'}),(200,{}),(200,{'user_id':'wrong','access_token':'t'})])
def test_fail_first(monkeypatch,http,body):
    users=['@a:example.org','@b:example.org']; tried=[]
    def login(base,user,password,ca="",device_id=""):
        tried.append(user);return http,'application/json',json.dumps(body)
    monkeypatch.setattr(accounts,'_login',login);monkeypatch.setattr(accounts,'_logout',lambda *a,**kw:True)
    a=answers.Answers({'STRICT_ACCOUNTS':'true'})
    assert not accounts.check(a,{'users':users,'workers':2,'passwords':['a','b'],'synapse_host':'http://localhost'})[0]
    assert tried==users[:1]
