import os, re, time, json, threading, subprocess, signal, shutil, secrets
from pathlib import Path
from datetime import datetime, timezone
from functools import wraps
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from flask import Flask, request, abort, redirect, Response, render_template_string
from waitress import serve

LIMIT=10_000_000_000
SEG=120
INTERVAL=120
ROOT=Path('/data'); ROOT.mkdir(exist_ok=True)
DB=ROOT/'profiles.json'
PASSWORD=os.environ['RECORDER_PASSWORD']
if len(PASSWORD)<12: raise RuntimeError('Password too short')
bucket=os.environ['BUCKET']
s3=boto3.client('s3',endpoint_url=os.environ['S3_ENDPOINT'],region_name=os.environ['S3_REGION'],aws_access_key_id=os.environ['S3_KEY'],aws_secret_access_key=os.environ['S3_SECRET'],config=Config(s3={'addressing_style':'path'},connect_timeout=10,read_timeout=30,retries={'max_attempts':2}))
app=Flask(__name__)
csrf=secrets.token_urlsafe(32)
lock=threading.RLock()
profiles=json.loads(DB.read_text()) if DB.exists() else {}
active={}
checks={}
def save():
    tmp=DB.with_suffix('.tmp'); tmp.write_text(json.dumps(profiles)); tmp.replace(DB)
def objects():
    return [o for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket,Prefix='videos/') for o in page.get('Contents',[])]
def used(): return sum(o['Size'] for o in objects())
def auth(fn):
    @wraps(fn)
    def inner(*a,**kw):
        x=request.authorization
        if not x or x.username!='admin' or not secrets.compare_digest(x.password or '',PASSWORD):
            return Response('Acceso privado',401,{'WWW-Authenticate':'Basic realm="Live Vault"'})
        if request.method=='POST' and not secrets.compare_digest(request.form.get('csrf',''),csrf): abort(403)
        return fn(*a,**kw)
    return inner
def state(n,s):
    with lock: checks[n]=s
def terminate(p):
    if p and p.poll() is None:
        try: os.killpg(p.pid,signal.SIGINT); p.wait(timeout=15)
        except subprocess.TimeoutExpired: os.killpg(p.pid,signal.SIGKILL); p.wait()
        except ProcessLookupError: pass
def enabled(n):
    with lock: return profiles.get(n,False)
def flush(folder,final=False):
    parts=sorted(folder.glob('*.mp4'))
    for f in (parts if final else parts[:-1]):
        size=f.stat().st_size
        if size<1024: continue
        if used()+size>LIMIT: return False
        probe=subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=codec_type','-of','csv=p=0',str(f)],capture_output=True,text=True,timeout=25)
        if probe.returncode or 'video' not in probe.stdout: continue
        key='videos/'+folder.name+'_'+f.name
        s3.upload_file(str(f),bucket,key,ExtraArgs={'ContentType':'video/mp4'})
        f.unlink()
    return True
def worker(n):
    p=None; folder=None
    try:
        if used()>LIMIT-100_000_000: state(n,'Espacio insuficiente'); return
        url='https://www.tiktok.com/@'+n+'/live'
        r=subprocess.run(['yt-dlp','--ignore-config','--no-playlist','--socket-timeout','20','--retries','0','-f','best[ext=mp4]/best','--dump-single-json',url],capture_output=True,text=True,timeout=55)
        if r.returncode:
            state(n,'Fuera de línea' if any(x in r.stderr.lower() for x in ['not currently live','not live','offline','not currently streaming']) else 'No se pudo verificar TikTok'); return
        i=json.loads(r.stdout)
        if not (i.get('is_live') or i.get('live_status')=='is_live'): state(n,'Fuera de línea'); return
        source=i.get('url')
        if not source or not source.startswith('https://'): state(n,'Formato no compatible'); return
        if not enabled(n): return
        folder=ROOT/('pending_'+n+'_'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'_'+secrets.token_hex(3)); folder.mkdir()
        hdr=''.join(k+': '+str(v)+'\r\n' for k,v in i.get('http_headers',{}).items() if '\n' not in str(v) and '\r' not in str(v))
        cmd=['ffmpeg','-nostdin','-loglevel','error','-rw_timeout','20000000']
        if hdr: cmd+=['-headers',hdr]
        cmd+=['-i',source,'-map','0:v:0','-map','0:a:0?','-c','copy','-f','segment','-segment_time',str(SEG),'-reset_timestamps','1','-segment_format','mp4','-segment_format_options','movflags=+faststart',str(folder/'%06d.mp4')]
        p=subprocess.Popen(cmd,start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        state(n,'Grabando')
        while p.poll() is None:
            if not enabled(n) or shutil.disk_usage(ROOT).free<80_000_000 or not flush(folder) or used()>LIMIT-50_000_000:
                terminate(p); break
            time.sleep(8)
        if flush(folder,True):
            state(n,'Grabación finalizada')
        else: state(n,'Almacenamiento lleno; fragmentos pendientes')
    except Exception as e:
        state(n,'Error: '+type(e).__name__)
    finally:
        terminate(p)
        if folder and folder.exists() and not any(folder.iterdir()): folder.rmdir()
        with lock: active.pop(n,None)
def monitor():
    last={}
    while True:
        try:
            with lock: names=[n for n,v in profiles.items() if v]
            # Recover closed segments before new recordings, never delete on upload failure.
            with lock: busy=bool(active)
            if not busy:
                for folder in ROOT.glob('pending_*'):
                    if folder.is_dir():
                        if not flush(folder,True): break
                        if not any(folder.iterdir()): folder.rmdir()
                for n in sorted(names,key=lambda n:last.get(n,0)):
                    if time.monotonic()-last.get(n,-1000)<INTERVAL: continue
                    with lock:
                        if active: break
                        last[n]=time.monotonic()
                        t=threading.Thread(target=worker,args=(n,),daemon=True); active[n]=t;t.start()
                    break
        except Exception as e: print('Monitor:',type(e).__name__,flush=True)
        time.sleep(5)
PAGE='''<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Live Vault</title><style>
:root{color-scheme:dark}*{box-sizing:border-box}body{background:#10141d;color:#eef3fb;font:15px system-ui;margin:0}main{max-width:760px;margin:auto;padding:22px 16px}h1{font-size:34px;margin:5px 0}small,p{color:#acb8ca}section,article{border:1px solid #354054;background:#181f2c;border-radius:15px;padding:16px;margin:12px 0}input,button,a.btn{font:inherit;padding:11px;border-radius:9px;border:1px solid #45526a}input{max-width:100%;background:#10141d;color:white}button,a.btn{background:#243b4b;color:#adfff1;text-decoration:none}progress{width:100%;accent-color:#7de6d1}form{margin:8px 0}strong{overflow-wrap:anywhere}a{color:#7de6d1}.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}</style><main><small>ARCHIVO PRIVADO</small><h1>Live Vault.</h1><p>Grabador automático de transmisiones públicas autorizadas.</p><section><h2>Almacenamiento: 10 GB</h2><p>{{ gb }} / 10 GB · {{ files|length }} fragmentos</p><progress max="10" value="{{ gb }}"></progress><p>{{ error }}</p><a href="/">Actualizar</a></section><h2>Agregar perfil</h2><section><form method="post" action="/add"><input type="hidden" name="csrf" value="{{ csrf }}"><input name="name" placeholder="@usuario" required maxlength="64"><button>Agregar</button><p><label><input type="checkbox" name="permission" required> Tengo autorización para archivar estas transmisiones públicas.</label></p></form></section><h2>Perfiles</h2>{% for n,v in profiles.items() %}<article><strong>@{{ n }}</strong><p>{{ states.get(n,'Pendiente') if v else 'Pausado' }}</p><form method="post" action="/toggle/{{ n }}"><input type="hidden" name="csrf" value="{{ csrf }}"><button>{{ 'Pausar' if v else 'Reanudar' }}</button></form></article>{% else %}<p>No hay perfiles.</p>{% endfor %}<h2>Grabaciones</h2>{% for f in files %}<article><strong>{{ f.Key.split('/')[-1] }}</strong><p>{{ (f.Size/1000000)|round(1) }} MB</p><div class="row"><a class="btn" href="/download/{{ f.Key.split('/')[-1] }}">Descargar MP4</a><form method="post" action="/delete/{{ f.Key.split('/')[-1] }}" onsubmit="return confirm('¿Eliminar este fragmento?')"><input type="hidden" name="csrf" value="{{ csrf }}"><button>Eliminar</button></form></div></article>{% else %}<p>Aún no hay archivos.</p>{% endfor %}<small>Fragmentos de aproximadamente 2 minutos. Una grabación simultánea. El crédito, la conectividad y los formatos de TikTok pueden limitar el servicio.</small></main></html>'''
@app.get('/')
@auth
def home():
    err=''
    try: items=sorted(objects(),key=lambda o:o['LastModified'],reverse=True)
    except Exception as e: items=[];err='No se pudo consultar almacenamiento: '+type(e).__name__
    with lock: names=dict(profiles); states=dict(checks)
    return render_template_string(PAGE,gb=round(sum(x['Size'] for x in items)/1e9,3),files=items,profiles=names,states=states,csrf=csrf,error=err)
@app.post('/add')
@auth
def add():
    n=request.form.get('name','').strip().lstrip('@').lower()
    if not re.fullmatch(r'[a-z0-9_.]{1,64}',n) or not request.form.get('permission'): abort(400)
    with lock:
        if n not in profiles and len(profiles)>=10: abort(400)
        profiles[n]=True;save()
    return redirect('/')
@app.post('/toggle/<n>')
@auth
def toggle(n):
    with lock:
        if n not in profiles: abort(404)
        profiles[n]=not profiles[n];save()
    return redirect('/')
def key(n):
    if not re.fullmatch(r'pending_[a-z0-9_.]+_\d{8}T\d{6}Z_[a-f0-9]{6}_\d+\.mp4',n): abort(404)
    return 'videos/'+n
@app.get('/download/<n>')
@auth
def download(n):
    k=key(n)
    try: s3.head_object(Bucket=bucket,Key=k)
    except ClientError: abort(404)
    return redirect(s3.generate_presigned_url('get_object',Params={'Bucket':bucket,'Key':k,'ResponseContentDisposition':'attachment; filename="'+n+'"'},ExpiresIn=300))
@app.post('/delete/<n>')
@auth
def delete(n):
    s3.delete_object(Bucket=bucket,Key=key(n));return redirect('/')
@app.get('/health')
def health(): return {'ok':True}
if __name__=='__main__':
    threading.Thread(target=monitor,daemon=True).start()
    serve(app,host='0.0.0.0',port=int(os.getenv('PORT','8080')),threads=4)
