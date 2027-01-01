import subprocess,os,time,json
from pathlib import Path
root=Path(__file__).resolve().parent
env=os.environ.copy()
base=Path('/Users/johnt/.reality-engine/pki/native')
for k,v in {'RE_TLS_CERT':base/'issued/lsp-1/chain.pem','RE_TLS_KEY':base/'issued/lsp-1/key.pem','RE_TLS_CA':base/'ca/ca.crt','RE_TLS_CRL':base/'ca/ca.crl','EI_FIXTURE_PORT_FILE':root/'fixture5.port','EI_FIXTURE_STOP_FILE':root/'fixture5.stop','RE_FREE_PORTS':'true'}.items():env[k]=str(v)
with (root/'evidence/lsp-fixture-05.log').open('w') as log:
 server=subprocess.Popen(['sbcl','--noinform','--disable-debugger','--script',str(root/'lsp-fixture.lisp')],env=env,stdout=log,stderr=subprocess.STDOUT)
 try:
  for _ in range(300):
   if (root/'fixture5.port').exists():break
   if server.poll() is not None:raise RuntimeError('fixture exited')
   time.sleep(.1)
  else:raise RuntimeError('fixture startup timeout')
  result=subprocess.run(['/tmp/v004-evidence/localAIStack-246/venv/bin/python',str(root/'qualify_lsp_reads.py')],capture_output=True,text=True,timeout=45)
  (root/'evidence/lsp-client-05.log').write_text(result.stdout+result.stderr)
  print(result.stdout+result.stderr)
  assert result.returncode==0
 finally:
  (root/'fixture5.stop').touch()
  try:server.wait(timeout=10)
  except subprocess.TimeoutExpired:server.terminate();server.wait(timeout=5)
 print('Fixture server stopped:',server.returncode)
