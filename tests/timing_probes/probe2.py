import sys; sys.path[:0]=[__file__.rsplit("/",2)[0], __file__.rsplit("/",3)[0]]; 
import json, pytest, time, random, requests
from collections import Counter
from game import attack_scheduler as sched, csnipe, dodge, snipe, incomings
from core.filemanager import FileManager
from game_sim import START, CAPTCHA, LOGIN, Wrapper
from timed_runner import new_game, run
from test_timing_sanity import attack, dodge_world, poll
def say(*a): print("  >>", *a)

def test_B1_gaps_real_latency(monkeypatch,tmp_path):
    out={}
    for gap in (0.2,0.5,1,2,3,4,5,7,10):
        errs=[]
        for seed in range(12):
            random.seed(seed); g=new_game(monkeypatch,tmp_path,latency=0.25); FileManager.remove_file("cache/scheduled_attacks.json"); FileManager.remove_file("cache/sched_calibration.json")
            g.village(1,500,500,axe=100); g.village(2,501,500,axe=100)
            attack(g,1,(510,510),START+2000,1800); attack(g,2,(511,510),START+2000+gap,1800)
            run(monkeypatch,g,"scheduled_attack_runner",START+300)
            errs.append(round(next(c.arrive_ms for c in g.commands if c.origin=='2')-(START+2000+gap)*1000))
        out[gap]=(sum(e>50 for e in errs),max(errs))
    say("gap: (late of 12, worst ms)",out)

def test_B2_same_village_wrong_command_recalled(monkeypatch,tmp_path):
    # clear and noble from one village to one target; noble meant 12ms behind; sent 5 min apart
    g=new_game(monkeypatch,tmp_path,latency=0.06); g.village(1,500,500,axe=5000,snob=1); land=START+2000.0
    g.travel[("1",(510,510))]=lambda u: 1800 if u.get("snob") else 1500
    sched.add_command({"id":"noble","origin_id":"1","target_x":510,"target_y":510,"units":{"snob":1},"arrival_ts":land+0.012,"send_ts":land-1800})
    sched.add_command({"id":"clear","origin_id":"1","target_x":510,"target_y":510,"units":{"axe":5000},"arrival_ts":land+0.010,"send_ts":land-1500,"guard":{"after_ms":int(land*1000)-5,"max_ms":15,"miss":"cancel"}})
    monkeypatch.setattr(sched,"_calibration",lambda:([],0))
    g.at(land-1500-0.2,lambda: setattr(g,"latency",0.16))   # this launch leaves ~50ms late
    g.at(land-1500+0.09,lambda: None)
    run(monkeypatch,g,"scheduled_attack_runner",land-1400)
    for c in g.commands: say(c.units,"arr %+dms"%(c.arrive_ms-land*1000),"RECALLED" if c.cancelled else "walking")
    say([(c["id"],c["status"],c["result"][-90:]) for c in sched.load_schedule()])

def test_B2b_two_snipes_same_village(monkeypatch,tmp_path):
    g=new_game(monkeypatch,tmp_path); g.village(1,500,500,spear=2000); g.travel[("1",(505,505))]=lambda u: 1200 if u["spear"]==500 else 1230
    land=int((START+1500)*1000)
    for n,(sp,tr) in enumerate(((501,1230),(500,1200))):
        snipe.arm({"id":"s%d"%n,"village_id":"1","target_x":505,"target_y":505,"units":{"spear":sp},"land_ms":land,"hit_ms":land+20,"max_delta_ms":15,"start_ts":land/1000-tr-20})
    g.at(land/1000-1200-0.05,lambda: setattr(g,"latency",0.3))
    run(monkeypatch,g,"snipe_runner",START+500)
    for c in g.commands: say(c.units,"arr %+dms"%(c.arrive_ms-land),"RECALLED" if c.cancelled else "walking")
    say([(s["id"],s["status"],s["result"]) for s in snipe.load_snipes()])

def test_B3_host_clock_off(monkeypatch,tmp_path):
    for skew in (2.5,4.0,-20):
        g=new_game(monkeypatch,tmp_path,skew=skew); FileManager.remove_file("cache/scheduled_attacks.json"); g.village(1,500,500,axe=100)
        attack(g,1,(510,510),START+2000,1800); run(monkeypatch,g,"scheduled_attack_runner",START+300)
        say("host clock off by",skew,"-> error ms",[round(c.arrive_ms-(START+2000)*1000) for c in g.commands])

def test_C1_fuzz_scheduler(monkeypatch,tmp_path):
    rnd=random.Random(5); bad=[]; tot=0; st=Counter()
    for seed in range(60):
        random.seed(seed); g=new_game(monkeypatch,tmp_path,latency=rnd.choice([.05,.15,.3]),seed=seed); FileManager.remove_file("cache/scheduled_attacks.json"); FileManager.remove_file("cache/sched_calibration.json")
        t=START+100
        for i in range(1,8):
            g.village(i,500+i,500,axe=100); t+=rnd.choice([0,0.3,1.5,4,8,20,60]); tr=1000+i*37
            attack(g,i,(600+i,510),t+tr,tr,id="%d"%i)
        want={str(i["origin_id"]):i["arrival_ts"]*1000 for i in sched.load_schedule()}
        sends={str(i["origin_id"]):i["send_ts"] for i in sched.load_schedule()}
        run(monkeypatch,g,"scheduled_attack_runner",t+60)
        for c in g.commands:
            tot+=1; e=c.arrive_ms-want[c.origin]
            if abs(e)>250: bad.append(round(e))
        st.update(c["status"] for c in sched.load_schedule())
    say("fuzz scheduler",tot,"sent; off by >250ms:",len(bad),"worst",max(bad,default=0),dict(st))

def test_C2_fuzz_csnipe(monkeypatch,tmp_path):
    rnd=random.Random(7); early=0; late=[]; n=0; st=Counter()
    for seed in range(120):
        random.seed(seed); g=new_game(monkeypatch,tmp_path,latency=rnd.choice([.05,.15,.3]),skew=rnd.uniform(-1,1),seed=seed); FileManager.remove_file("cache/csnipes.json")
        base=g.latency; real=g.request
        g.village(1,500,500,spear=1000); g.travel[("1",(540,540))]=7200
        def req(m,u,d=None,real=real,g=g,base=base):
            g.latency=max(.02,base+rnd.uniform(-.04,.08)); return real(m,u,d)
        g.request=req
        if seed%3==0: g.faults.append(lambda m,u: requests.ConnectionError() if rnd.random()<.04 else None)
        back=int((START+rnd.uniform(300,1100))*1000)
        w=rnd.choice([0,0,100,1900])
        csnipe.arm({"village_id":"1","target_x":540,"target_y":540,"units":{"spear":500},"return_ms":back,"start_ts":START+5,**({"window_ms":w} if w else {})})
        run(monkeypatch,g,"csnipe_runner",START+1300); s=csnipe.load_snipes()[0]; st[s["status"]]+=1
        stuck=[c for c in g.commands if not c.cancelled]
        last=[c for c in g.commands if c.units.get("spear")==500 and c.cancelled]
        if last:
            n+=1; d=last[-1].return_ms-back
            if d<0: early+=1; say("EARLY",seed,d,s["status"],s["result"])
            else: late.append(d)
            if s.get("delta_ms") is not None and abs(s["delta_ms"]-d)>5: say("reported",s["delta_ms"],"really",d,s["result"])
        if stuck: say("left walking",seed,[c.units for c in stuck],s["status"],s["result"][:110])
    say("fuzz csnipe",n,"early",early,"median late",sorted(late)[len(late)//2],"max",max(late),dict(st))

@pytest.mark.parametrize("drop",[0,.05])
def test_C3_fuzz_dodge(monkeypatch,tmp_path,drop):
    rnd=random.Random(11); hit_home=[]; stuck=[]; st=Counter(); hits_n=0
    for seed in range(60):
        random.seed(seed); g=new_game(monkeypatch,tmp_path,latency=rnd.choice([.1,.3]),seed=seed); FileManager.remove_file("cache/dodges.json")
        for f in FileManager.list_directory("cache/incomings"): FileManager.remove_file("cache/incomings/"+f)
        v={i:(400+i*3,500,{"spear":1000}) for i in range(1,7)}; v[99]=(300,300,{"spear":1}); dodge_world(g,tmp_path,v)
        cid=1000
        for vid in range(1,7):
            t=START+rnd.uniform(200,900)
            for _ in range(rnd.choice([1,1,2,4])):
                cid+=1; g.incoming(cid,(100,100),vid,int(t*1000)+rnd.randrange(1000),rnd.choice(["DODGE THIS"]*4+["Aanval"])); t+=rnd.choice([.2,5,100,250,400,900])
        for k in range(1,12): g.at(START+k*300-295,lambda:poll(g))
        if drop: g.faults.append(lambda m,u: requests.ConnectionError() if rnd.random()<drop else None)
        run(monkeypatch,g,"dodge_runner",START+5000)
        for i in g.incomings:
            if "DODGE" not in i["label"]: continue
            hits_n+=1
            out=any(c.origin==i["target"] and c.send_ms<i["arrive_ms"] and not(c.cancelled and c.return_ms<=i["arrive_ms"]) for c in g.commands)
            if not out: 
                e=[d for d in dodge.load_dodges() if str(i["id"]) in d["incoming_ids"]]
                hit_home.append((seed,i["target"],e[0]["status"] if e else None,(e[0].get("result") or "")[:90] if e else ""))
        for c in g.commands:
            if not c.cancelled: stuck.append((seed,c.origin,[ (d["status"],d["result"][:100]) for d in dodge.load_dodges() if d["village_id"]==c.origin][:3]))
        st.update(d["status"] for d in dodge.load_dodges())
    say("fuzz dodge drop",drop,"hits",hits_n,"troops home at hit",len(hit_home),"left walking",len(stuck),dict(st))
    for x in Counter((h[2],h[3]) for h in hit_home).most_common(6): say("  home:",x)
    for s in stuck[:5]: say("  walking:",s)

def test_C4_incoming_parse(monkeypatch,tmp_path):
    rnd=random.Random(3); wrong=0
    for k in range(300):
        g=new_game(monkeypatch,tmp_path,latency=rnd.choice([.05,.5,2]),skew=rnd.uniform(-3,3)); g.now+=rnd.uniform(0,86400*2); g.village(1,500,500)
        a=g.server_ms+int(rnd.uniform(3000,40*3600*1000)); g.incoming(5,(1,1),1,a)
        c=poll(g)
        if not c or c[0]["arrival_ms"]!=a: wrong+=1
    say("incoming arrival ms read wrong:",wrong,"of 300")
