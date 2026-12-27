"""directsdk_image_limits.py CLAUDE_BINARY FOLDER_OF_IMAGES (opt-in, offline: a loopback peer, no account)

Which pictures does Claude Code keep byte for byte when they arrive as a tool result on the running process? One live session, one picture per call."""
import sys, os, json, base64, tempfile, threading, importlib.util
from http.server import ThreadingHTTPServer
from pathlib import Path
root = Path(__file__).resolve().parents[1]; D = Path(sys.argv[2])
sys.path[:0]=[str(root),str(root/'evals')]; import directsdk_cache_continuity as cc
base=tempfile.mkdtemp(prefix='sizes-'); core=os.environ.get('PYTHONPATH', ''); os.environ.clear(); os.environ.update(cc.isolated_env(base,1,True),TMPDIR=tempfile.gettempdir(),HERMES_DISABLE_LAZY_INSTALLS='1',PYTHONPATH=core)
spec=importlib.util.spec_from_file_location('sizes_directsdk',root/'directsdk.py'); native=importlib.util.module_from_spec(spec); spec.loader.exec_module(native)
native.SESSION_IMAGE_CHARS=native.SESSION_IMAGE_SIDE=10**9  # measure Claude Code's limit, not the plugin's own
with ThreadingHTTPServer(('127.0.0.1',0),cc.Peer) as peer:
    peer.wires,peer.tool_count,peer.paths,peer.signers=[],1,[],{}; peer.timings,peer.stream,peer.stream_gap,peer.long_tool=[],False,0,False
    threading.Thread(target=peer.serve_forever,daemon=True).start(); client=native.Client(command=sys.argv[1],env=cc.isolated_env(base,peer.server_port,True,True),timeout=240)
    for f in sorted(D.iterdir()):
        data=base64.b64encode(f.read_bytes()).decode(); kind={'jpg':'jpeg'}.get(f.suffix[1:],f.suffix[1:]); h=[{'role':'system','content':cc.SYSTEM},{'role':'user','content':f'Public question {f.name}'}]
        a=client.create(model='claude-opus-5-6',messages=h,tools=cc.TOOLS).choices[0].message.model_dump(); h.append(a)
        h+=[{'role':'tool','tool_call_id':c['id'],'content':[{'type':'text','text':'Screenshot:'},{'type':'image_url','image_url':{'url':f'data:image/{kind};base64,{data}'}}]} for c in a['tool_calls']]
        b=client.create(model='claude-opus-5-6',messages=h,tools=cc.TOOLS)
        got=[n for m in peer.wires[-1]['messages'] for n in cc.nodes(m['content']) if isinstance(n,dict) and n.get('type')=='image']; g=got[-1]['source'] if got else {}
        print(f"{f.name:22} {len(data):8} chars {'KEPT' if g.get('data')==data and g.get('media_type')=='image/'+kind else 'CHANGED to %s %d'%(g.get('media_type'),len(g.get('data','')))} | {b.usage.model_dump()['native_admission'].get('session')}",flush=True); native._session_shutdown()
    client.close(); peer.shutdown()
