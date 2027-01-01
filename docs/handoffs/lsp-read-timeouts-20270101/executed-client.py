"""Isolated real-Lisp TLS reproduction. Existing PKI used read-only; no issuance."""
import sys, ssl, time, json, hashlib
from pathlib import Path
import httpx
root=Path(__file__).resolve().parent
sys.path.insert(0,str(root/'localAIStack/services/api'))
from core.engine_reads import ENGINE_SNAPSHOT_TIMEOUT
port=int((root/'fixture5.port').read_text())
ctx=ssl.create_default_context(cafile='/Users/johnt/.reality-engine/pki/native/ca/ca.crt')
ctx.minimum_version=ssl.TLSVersion.TLSv1_3
ctx.load_cert_chain('/Users/johnt/.reality-engine/pki/native/issued/harness/chain.pem','/Users/johnt/.reality-engine/pki/native/issued/harness/key.pem')
rows=[]
try:
 for name,budget in [('old-sensor',httpx.Timeout(1.0,connect=5.0)),('snapshot-read',ENGINE_SNAPSHOT_TIMEOUT)]:
  before=(root/'evidence/lsp-fixture-05.log').read_text().count('[ERROR]')
  t=time.monotonic()
  with httpx.Client(verify=ctx,timeout=budget,trust_env=False) as c:
   try:
    r=c.get(f'https://127.0.0.1:{port}/snapshot');r.raise_for_status();body=r.json()
    result={'status':r.status_code,'bytes':len(r.content),'sha256':hashlib.sha256(r.content).hexdigest(),'cells':len(body['state']['perceptualSpace'])}
   except httpx.ReadTimeout:result={'error':'ReadTimeout'}
  if name == 'old-sensor':
   # The abandoned response may still be serializing/writing after timeout.
   # Wait for its transport failure before starting the successful control.
   deadline=time.monotonic()+15
   while time.monotonic()<deadline:
    if (root/'evidence/lsp-fixture-05.log').read_text().count('[ERROR]')>before:break
    time.sleep(.1)
   time.sleep(.5)
  else:time.sleep(2)
  result.update(case=name,elapsedSeconds=round(time.monotonic()-t,3),serverErrorDelta=(root/'evidence/lsp-fixture-05.log').read_text().count('[ERROR]')-before)
  rows.append(result)
 (root/'evidence/lsp-tls-qualification.json').write_text(json.dumps(rows,indent=2)+'\n')
 assert rows[0].get('error')=='ReadTimeout'
 assert rows[0]['serverErrorDelta']>0
 assert rows[1].get('status')==200 and rows[1]['cells']==7600
 assert rows[1]['serverErrorDelta']==0
 print(json.dumps(rows,indent=2))
 (root/'evidence/lsp-tls-qualification.json').write_text(json.dumps(rows,indent=2)+'\n')
finally:(root/'fixture5.stop').touch()
