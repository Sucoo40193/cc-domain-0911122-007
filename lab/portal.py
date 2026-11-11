import contextlib,json,secrets,sqlite3,threading,hashlib
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit,parse_qs
from decimal import Decimal,InvalidOperation
class Portal:
    def __init__(self,path):
        self.path=str(path);self.lock=threading.RLock();self.sessions={};self.drop_next=False
        with sqlite3.connect(self.path) as c:c.execute('CREATE TABLE IF NOT EXISTS receipts(request_id TEXT PRIMARY KEY,receipt TEXT,payload TEXT,digest TEXT)')
    def login(self):
        token=secrets.token_hex(12);self.sessions[token]=True;return token
    def save(self,p):
        required={'request_id','party','cutoff','source_digest','rows'}
        if set(p)!=required or not p['request_id'] or not p['rows']:raise ValueError('申请字段不完整')
        if p['party'] not in ['customer-a','customer-b']:raise ValueError('客户无效')
        seen=set()
        for r in p['rows']:
            if set(r)!={'key','currency','amount','difference','reason'} or r['key'] in seen:raise ValueError('明细身份冲突')
            seen.add(r['key']);digits={'CNY':2,'USD':2,'JPY':0}.get(r['currency'])
            if digits is None:raise ValueError('币种无效')
            value=Decimal(r['amount'])
            if not value.is_finite() or value<0 or value.as_tuple().exponent < -digits:raise ValueError('金额精度错误')
            if r['difference'] and not r['reason'].strip():raise ValueError('差异原因必填')
        raw=json.dumps(p,ensure_ascii=False,sort_keys=True,separators=(',',':'));digest=hashlib.sha256(raw.encode()).hexdigest()
        with self.lock,sqlite3.connect(self.path) as c:
            old=c.execute('SELECT receipt,digest FROM receipts WHERE request_id=?',(p['request_id'],)).fetchone()
            if old:
                if old[1]!=digest:raise ValueError('申请号已绑定其他明细')
                return {'receipt':old[0],'digest':old[1],'request_id':p['request_id'],'reused':True}
            receipt='receipt-'+secrets.token_hex(5);c.execute('INSERT INTO receipts VALUES(?,?,?,?)',(p['request_id'],receipt,raw,digest));return {'receipt':receipt,'digest':digest,'request_id':p['request_id'],'reused':False}
    def lookup(self,key):
        with sqlite3.connect(self.path) as c:r=c.execute('SELECT receipt,digest,payload FROM receipts WHERE request_id=?',(key,)).fetchone()
        return {'exists':False,'request_id':key,'can_submit':True} if r is None else {'exists':True,'receipt':r[0],'digest':r[1],'payload':json.loads(r[2])}
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def send(self,status,data,kind='application/json; charset=utf-8',cookie=None):
        raw=data if isinstance(data,bytes) else json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(raw)))
        if cookie:self.send_header('Set-Cookie',cookie)
        self.end_headers();self.wfile.write(raw)
    def do_GET(self):
        path=urlsplit(self.path)
        if path.path in ['/','/app.js']:
            name='index.html' if path.path=='/' else 'app.js';kind='text/html; charset=utf-8' if name.endswith('html') else 'text/javascript; charset=utf-8'
            return self.send(200,(Path(__file__).parent/name).read_bytes(),kind)
        if path.path=='/receipt':return self.send(200,self.server.portal.lookup(parse_qs(path.query).get('request_id',[''])[0]))
        self.send(404,{'error':'页面不存在'})
    def do_POST(self):
        try:
            size=int(self.headers.get('Content-Length',0))
            if size>100000:raise ValueError('内容过大')
            body=json.loads(self.rfile.read(size))
            if self.path=='/login':
                if body!={'user':'operator','password':'local-demo'}:return self.send(403,{'error':'登录信息不符'})
                token=self.server.portal.login();return self.send(200,{'ok':True},cookie='portal='+token+'; HttpOnly; SameSite=Strict; Path=/')
            if self.path=='/control':
                if body.get('expire_sessions'):self.server.portal.sessions.clear()
                self.server.portal.drop_next=bool(body.get('drop_next'));return self.send(200,{'ok':True})
            token=self.headers.get('Cookie','').removeprefix('portal=')
            if token not in self.server.portal.sessions:return self.send(401,{'error':'会话已失效，请重新登录'})
            if self.path=='/submit':
                result=self.server.portal.save(body)
                if self.server.portal.drop_next:self.server.portal.drop_next=False;self.connection.shutdown(2);self.connection.close();return
                return self.send(200,result)
            self.send(404,{'error':'操作不存在'})
        except (ValueError,TypeError,KeyError,InvalidOperation) as exc:self.send(422,{'error':str(exc)})
@contextlib.contextmanager
def serving(path):
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.portal=Portal(path);t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
    try:yield 'http://127.0.0.1:'+str(server.server_port),server.portal
    finally:server.shutdown();server.server_close();t.join()
if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('--port',type=int,default=8765);p.add_argument('--db',default='/tmp/confirmation-portal.sqlite3');a=p.parse_args()
    s=ThreadingHTTPServer(('127.0.0.1',a.port),Handler);s.portal=Portal(a.db);print('函证门户端口',s.server_port,flush=True);s.serve_forever()
