import sys; sys.path[:0]=[__file__.rsplit("/",2)[0], __file__.rsplit("/",3)[0]]
import json, pytest, time
from game import attack_scheduler as sched, csnipe, dodge, snipe, incomings
from core.filemanager import FileManager
from game_sim import START, CAPTCHA, LOGIN, Wrapper
from timed_runner import new_game, run
from test_timing_sanity import attack, dodge_world, poll
def say(*a): print("  >>", *a)
def show(game):
    for c in game.commands: say(c.kind, c.origin, c.target, c.units, "sent+%.2f"%(c.send_ms/1000-START), "arr+%.3f"%(c.arrive_ms/1000-START), "RECALLED home+%.1f"%(c.return_ms/1000-START) if c.cancelled else "walking")

@pytest.mark.parametrize("gap",[0.5,1,3,6,10,14,16,20])
def test_A1_two_attacks_apart(monkeypatch,tmp_path,gap):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=100); g.village(2,501,500,axe=100)
    attack(g,1,(510,510),START+2000,1800); attack(g,2,(511,510),START+2000+gap,1800)
    run(monkeypatch,g,"scheduled_attack_runner",START+300)
    say("gap",gap,"errors ms",[round(c.arrive_ms-(START+2000+(gap if c.origin=='2' else 0))*1000) for c in g.commands])

@pytest.mark.parametrize("before",[2,10,20,40])
def test_A2_single_during_train(monkeypatch,tmp_path,before):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=4000,light=400,snob=5); g.village(2,501,500,axe=100)
    waves,_=sched.split_train({"axe":4000,"light":400,"snob":5},escort={"light":50})
    attack(g,1,(510,510),START+2000,1800,waves=waves); attack(g,2,(511,510),START+2000-before,1800)
    run(monkeypatch,g,"scheduled_attack_runner",START+300)
    say("single",before,"s before train; error ms",[round(c.arrive_ms-(START+2000-before)*1000) for c in g.commands if c.origin=='2'], "train", [round(c.arrive_ms-(START+2000)*1000) for c in g.commands if c.origin=='1'])

@pytest.mark.parametrize("other",[True,False])
def test_A3_restart_while_sending(monkeypatch,tmp_path,other):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=100,snob=1); g.village(2,501,500,axe=100)
    attack(g,1,(510,510),START-7200+1800,1800,units={"snob":1},status="sending",claimed_at=int(START-7200))
    if other: attack(g,2,(511,510),START+2000,1800)
    run(monkeypatch,g,"scheduled_attack_runner",START+300)
    show(g); say([ (c["status"],c.get("result")) for c in sched.load_schedule()], "messages",g.sent)

@pytest.mark.parametrize("needle",["screen=place&target_type","try=confirm","screen=overview"])
def test_A4_one_dropped_request(monkeypatch,tmp_path,needle):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=100)
    attack(g,1,(510,510),START+2000,1800); g.fail_once(needle)
    run(monkeypatch,g,"scheduled_attack_runner",START+300)
    say(needle,[round(c.arrive_ms-(START+2000)*1000) for c in g.commands],[ (c["status"],c.get("result")) for c in sched.load_schedule()],"messages",g.sent)

def test_A5_no_duration(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=100)
    attack(g,1,(510,510),START+2000,1800); real=g.confirm_page
    g.confirm_page=lambda v,d: real(v,d).replace("data-duration","data-other")
    run(monkeypatch,g,"scheduled_attack_runner",START+300)
    say("error ms",[round(c.arrive_ms-(START+2000)*1000) for c in g.commands],[ (c["status"],c.get("result")) for c in sched.load_schedule()])

def test_A6_travel_longer(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=100)
    attack(g,1,(510,510),START+2000,1800); g.travel[("1",(510,510))]=2700
    run(monkeypatch,g,"scheduled_attack_runner",START+300)
    say("error s",[round(c.arrive_ms/1000-(START+2000)) for c in g.commands],[ (c["status"],c.get("result")) for c in sched.load_schedule()])

def test_A7_guard_same_village(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=5000,snob=1)
    land=START+4000.0
    g.travel[("1",(510,510))]=lambda u: 3500 if u.get("snob") else 1800
    # the clear leaves later than the noble; noble 12ms behind it. Order: noble first (longer), so guard clear? use the clear guarded vs noble
    clear=sched.add_command({"origin_id":"1","target_x":510,"target_y":510,"units":{"snob":1},"arrival_ts":land+0.012,"send_ts":land-3500})
    sched.add_command({"origin_id":"1","target_x":510,"target_y":510,"units":{"axe":5000},"arrival_ts":land,"send_ts":land-1800,"guard":{"after_ms":int(land*1000)-20,"max_ms":15,"miss":"cancel"}})
    monkeypatch.setattr(sched,"_calibration",lambda:([],0))
    lat=[0]
    g.at(land-1800-0.5,lambda: setattr(g,"latency",0.02))
    run(monkeypatch,g,"scheduled_attack_runner",land-1700)
    show(g); say([ (c["units"],c["status"],c.get("result")) for c in sched.load_schedule()])

def test_A8_refused_launch_recalls_other(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,spear=1000,snob=2)
    g.travel[("1",(540,540))]=7200
    back=int((START+1100)*1000)
    g.at(START+10,lambda: g.send("1",(540,540),{"snob":1},"attack"))   # the player's own noble, same target
    g.fail_once("popup_command",'{"error":["Niet genoeg troepen"]}')
    csnipe.arm({"village_id":"1","target_x":540,"target_y":540,"units":{"spear":500},"return_ms":back,"start_ts":START+20})
    monkeypatch.setattr(csnipe,"PROBE_MIN_LEAD_MS",10**12)
    run(monkeypatch,g,"csnipe_runner",START+1200)
    show(g); say(csnipe.load_snipes()[0]["result"])

def test_A8b_guard_unread_recalls_other(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,axe=5000,snob=1)
    g.at(START+100,lambda: g.send("1",(510,510),{"axe":2000},"attack",travel=3000))
    noble=START+2000.0
    attack(g,1,(510,510),noble-0.010,1800,units={"snob":1},guard={"before_ms":int(noble*1000),"max_ms":30,"group":"n"})
    real=g.outgoing_rows
    g.outgoing_rows=lambda vid: "" if False else real(vid).replace("zzz","")
    # our command is missing from the list (view hiccup): only the player's own is there
    def rows(vid):
        keep=g.commands; g.commands=[c for c in keep if "snob" not in c.units]
        try: return real(vid)
        finally: g.commands=keep
    g.outgoing_rows=rows
    run(monkeypatch,g,"scheduled_attack_runner",START+300)
    show(g); say([ (c["status"],c.get("result")) for c in sched.load_schedule()])

@pytest.mark.parametrize("answer",[CAPTCHA,LOGIN],ids=["captcha","login"])
def test_A9_dodge_cancel_blocked(monkeypatch,tmp_path,answer):
    g=new_game(monkeypatch,tmp_path)
    dodge_world(g,tmp_path,{1:(500,500,{"spear":1000}),2:(560,500,{"spear":1})})
    hit=int((START+600)*1000); g.incoming(77,(400,400),1,hit,"Ram DODGE THIS"); g.at(START+5,lambda:poll(g))
    block=[False]; g.faults.append(lambda m,u: answer if block[0] else None)
    g.at(START+530,lambda:block.__setitem__(0,True)); g.at(START+620,lambda:block.__setitem__(0,False))
    run(monkeypatch,g,"dodge_runner",START+1200)
    show(g); d=dodge.load_dodges()[0]; say(d["status"],"|",d["result"],"| messages",g.sent)

def test_A9b_csnipe_cancel_blocked(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,spear=1000); g.travel[("1",(540,540))]=7200
    csnipe.arm({"village_id":"1","target_x":540,"target_y":540,"units":{"spear":500},"return_ms":int((START+1100)*1000),"start_ts":START+20})
    block=[False]; g.faults.append(lambda m,u: CAPTCHA if block[0] else None)
    g.at(START+400,lambda:block.__setitem__(0,True)); g.at(START+640,lambda:block.__setitem__(0,False))
    run(monkeypatch,g,"csnipe_runner",START+1200)
    show(g); d=csnipe.load_snipes()[0]; say(d["status"],"|",d["result"])

def test_A9c_snipe_recall_blocked(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,spear=1000); g.travel[("1",(505,505))]=1200
    land=int((START+1500)*1000)
    snipe.arm({"village_id":"1","target_x":505,"target_y":505,"units":{"spear":500},"land_ms":land,"hit_ms":land+20,"max_delta_ms":15,"start_ts":land/1000-1290})
    g.fail_once("action=cancel",CAPTCHA)
    g.at(START+299,lambda:setattr(g,"latency",0.3))
    run(monkeypatch,g,"snipe_runner",START+400)
    show(g); d=snipe.load_snipes()[0]; say(d["status"],"|",d["result"])

def test_A10_snipe_one_dropped_sync(monkeypatch,tmp_path):
    for needle in ("mode=units","screen=place&target_type","try=confirm"):
        g=new_game(monkeypatch,tmp_path); FileManager.remove_file("cache/snipes.json")
        g.village(1,500,500,spear=1000); g.travel[("1",(505,505))]=1200; land=int((START+1500)*1000)
        snipe.arm({"village_id":"1","target_x":505,"target_y":505,"units":{"spear":500},"land_ms":land,"start_ts":land/1000-1290})
        g.fail_once(needle); run(monkeypatch,g,"snipe_runner",START+400)
        say(needle,len(g.commands),"sent |",snipe.load_snipes()[0]["status"],snipe.load_snipes()[0]["result"])

def test_A11_restart_snipes(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,spear=1000); g.travel[("1",(505,505))]=1200; land=int((START+1500)*1000)
    snipe.arm({"village_id":"1","target_x":505,"target_y":505,"units":{"spear":500},"land_ms":land,"start_ts":START-10,"status":"running","claimed_at":int(START-5)})
    run(monkeypatch,g,"snipe_runner",START+4*3600)
    say("snipe: commands",len(g.commands),snipe.load_snipes()[0]["status"] if snipe.load_snipes() else None,g.sent)
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,spear=1000)
    c=g.send("1",(540,540),{"spear":500},travel=7200)
    csnipe.arm({"village_id":"1","target_x":540,"target_y":540,"units":{"spear":500},"return_ms":int((START+1000)*1000),"start_ts":START-10,"status":"running","claimed_at":int(START-5),"send_ms":c.send_ms,"outgoing_id":c.id,"cancel_ms":int((START+500)*1000)})
    run(monkeypatch,g,"csnipe_runner",START+4*3600); show(g)
    say("csnipe:",csnipe.load_snipes()[0]["status"] if csnipe.load_snipes() else None,g.sent)

def test_A12_rename_user_agent(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); seen=[]
    monkeypatch.setattr(snipe,"load_label_endpoint",lambda:{"screen":"info_command","params":{}})
    monkeypatch.setattr(snipe,"rename_command_ingame",lambda *a,**k:(seen.append(a[4]),{"ok":True})[1])
    snipe._rename_kept(Wrapper(g),"x",1,"name"); say("user agent passed:",seen)

@pytest.mark.parametrize("n",[5,15,30])
def test_A14_many_dodges(monkeypatch,tmp_path,n):
    g=new_game(monkeypatch,tmp_path,latency=0.25)
    v={i:(400+i,500,{"spear":1000}) for i in range(1,n+1)}; v[99]=(300,300,{"spear":1})
    dodge_world(g,tmp_path,v); hit=int((START+600)*1000)
    for i in range(1,n+1): g.incoming(100+i,(100,100),i,hit+i*50,"DODGE THIS")
    g.at(START+5,lambda:poll(g)); run(monkeypatch,g,"dodge_runner",START+1500)
    out=[c for c in g.commands]; home=[c for c in out if c.cancelled]
    say(n,"left",len(out),"home",len(home),"latest send before hit s",round(min(hit-c.send_ms for c in out)/1000) if out else None,"back after hit s",[round((c.return_ms-hit)/1000,1) for c in home][:40])
    from collections import Counter; say(Counter(d["status"] for d in dodge.load_dodges()))
