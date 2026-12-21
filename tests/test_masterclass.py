import asyncio, hashlib, hmac, json, os, secrets, sys
sys.path.insert(0, os.path.expanduser("~/workspace/freefall-plus-masterclass/deb-tree/usr/lib/freefall-plus/src"))
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

def test_model_catalog_free_first_badges():
    from freefall.gui import parse_model_catalog, model_label
    payload={"data":[
        {"id":"paid/model","pricing":{"prompt":"1","completion":"1"},"architecture":{"input_modalities":["text"]},"supported_parameters":[]},
        {"id":"nvidia/nemotron-3.5-super-vl:free","pricing":{"prompt":"0","completion":"0"},"architecture":{"input_modalities":["text","image"]},"supported_parameters":["tools"],"context_length":1000000}]}
    e=parse_model_catalog(payload)
    assert e[0]["id"].endswith(":free") and e[0]["free"] and e[0]["vision"]
    assert "Free" in model_label(e[0])

def test_presets_present():
    from freefall.gui import PROVIDER_CATALOGS
    assert set(PROVIDER_CATALOGS)>={"kilo","openrouter","nvidia","google","ollama"}
    assert PROVIDER_CATALOGS["kilo"]["default"]=="nvidia/nemotron-3.5-super-vl:free"
    assert PROVIDER_CATALOGS["openrouter"]["default"]=="openrouter/free"

def test_portal_keysyms_and_dry_commands():
    from freefall.portal_linux import keysym_for, execute_command_line
    assert keysym_for("enter")==0xFF0D and keysym_for("a")==97 and keysym_for("f5")==0xFFC2
    class FakeRD:
        def __init__(self): self.calls=[]
        def move(self,x,y): self.calls.append(("move",x,y))
        def button(self,b,p): self.calls.append(("button",b,p))
        def axis(self,dx,dy): self.calls.append(("axis",dx,dy))
        def keysym(self,s,p): self.calls.append(("key",s,p))
    rd=FakeRD()
    assert execute_command_line(rd,"click 10 20")["ok"]
    assert execute_command_line(rd,'type "hi"')["ok"]
    assert execute_command_line(rd,"press ctrl+l")["ok"]
    assert execute_command_line(rd,"bogusverb 1")["ok"] is False

def test_gui_smoke_and_modes():
    from PySide6.QtWidgets import QApplication
    app=QApplication.instance() or QApplication([])
    from freefall.gui import FreefallGUI
    w=FreefallGUI()
    assert w.btn_drive.isEnabled()
    assert "guide" in w.btn_live.text()
    assert set(w.provider_chips)>={"kilo","openrouter","nvidia","google","ollama"}
    w._set_mode("guide"); assert w.selected_mode=="guide"
    w.close()

def test_brain_session_owner_drive_consent():
    async def run():
        import websockets
        from freefall.gui import BrainProcess
        token_env={"KILO_API_KEY":"kilo_pat_fake_test_key"}
        bp=BrainProcess(provider="kilo",model="kilo:nvidia/nemotron-3.5-super-vl:free",env=token_env)
        assert bp.start()
        try:
            for _ in range(50):
                try:
                    ws=await websockets.connect("ws://127.0.0.1:8765/v1/session"); break
                except Exception: await asyncio.sleep(0.2)
            nonce=secrets.token_hex(24)
            proof=hmac.new(bp.owner_token.encode(),b"freefall owner app\n"+nonce.encode(),hashlib.sha256).hexdigest()
            payload={"mode":"drive","modes":["dry-run","guide","background","drive"],
                     "platform":"linux","displays":[{"id":0}],"capabilities":[],
                     "capture":"screen","target_app":None,"drive_consent":True,
                     "confirmations":True,"owner_nonce":nonce,"owner_proof":proof}
            await ws.send(json.dumps({"type":"session.create","data":payload}))
            msg=json.loads(await asyncio.wait_for(ws.recv(),10))
            assert msg["type"]=="session.created", msg
            assert "kilo" in msg["data"]["provider"]
            await ws.close()
        finally:
            bp.stop()
        await asyncio.sleep(0.5)
        import socket
        s=socket.socket(); s.settimeout(1)
        assert s.connect_ex(("127.0.0.1",8765))!=0, "port still listening after stop"
    asyncio.run(run())
