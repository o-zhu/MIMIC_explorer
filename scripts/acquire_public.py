"""New bounded acquisition; not the missing frozen manifest. Run locally."""
import argparse, csv, hashlib, json, math, re, time
from pathlib import Path
import numpy as np
import requests
import wfdb
BASE="https://physionet.org/files/mimic3wdb-matched/1.0/"
PN="mimic3wdb-matched/1.0"
ALIASES={"hr":("HR",),"spo2":("SPO2",),"map":("ABPMEAN","ARTMEAN"),"rr":("RESP","RR")}
UNITS={"hr":{"bpm","beats/min"},"spo2":{"%","percent"},"map":{"mmhg"},"rr":{"rpm","bpm","breaths/min"}}
BOUNDS={"hr":(20,250),"spo2":(0,100),"map":(10,200),"rr":(0,100)}
def main():
    p=argparse.ArgumentParser()
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--limit",type=int,default=25)
    p.add_argument("--delay",type=float,default=1.5)
    a=p.parse_args()
    if a.limit<1 or a.delay<1: p.error("limit >=1, delay >=1")
    a.out.mkdir(parents=True,exist_ok=False)
    r=requests.get(BASE+"RECORDS-numerics",timeout=45);r.raise_for_status()
    index=r.content;(a.out/"RECORDS-numerics").write_bytes(index)
    first={}
    for line in index.decode().splitlines():
        path=line.strip().removeprefix("matched/").removeprefix("./")
        m=re.fullmatch(r"p\d{2}/(p\d{6})/[^/]+n",path)
        if m: first.setdefault(m.group(1),path)
    if not first: raise RuntimeError("No recognizable numeric paths")
    meta={"source":BASE,"index_sha256":hashlib.sha256(index).hexdigest(),"distinct_index_people":len(first),"requested":min(a.limit,len(first)),"selection":"first index-listed numeric recording, no fallback","clock":"recording start","coverage":"full hour with >=30/60 valid native samples","wfdb":wfdb.__version__,"numpy":np.__version__}
    with (a.out/"hourly.csv").open("w",newline="") as f,(a.out/"attempts.jsonl").open("w") as log:
        writer=csv.writer(f);writer.writerow(["person_id","hour","signal","value"])
        for person,path in list(first.items())[:a.limit]:
            attempt={"person_id":person,"record":path}
            try:
                folder,name=path.rsplit("/",1)
                h=wfdb.rdheader(name,pn_dir=PN+"/"+folder)
                attempt.update(fs=h.fs,sig_len=h.sig_len,names=h.sig_name,units=h.units)
                if not math.isclose(h.fs,1/60,rel_tol=1e-5,abs_tol=1e-8): attempt["status"]="excluded_nonminute"
                elif h.sig_len<60: attempt["status"]="excluded_no_full_hour"
                else:
                    selected={}
                    for sig,aliases in ALIASES.items():
                        idx=[i for i,x in enumerate(h.sig_name) if re.sub(r"[^A-Z0-9]","",x.upper()) in aliases and h.units[i].lower().strip() in UNITS[sig]]
                        if len(idx)==1: selected[sig]=idx[0]
                    if not {"hr","spo2"}<=set(selected): attempt["status"]="excluded_required_channels"
                    else:
                        length=min(h.sig_len//60,24)*60
                        rec=wfdb.rdrecord(name,pn_dir=PN+"/"+folder,sampfrom=0,sampto=length,channels=list(selected.values()),physical=True)
                        if rec.p_signal.shape!=(length,len(selected)): raise RuntimeError("Unexpected decoded dimensions")
                        rows=[]
                        for j,sig in enumerate(selected):
                            lo,hi=BOUNDS[sig]
                            for hour in range(length//60):
                                v=rec.p_signal[hour*60:(hour+1)*60,j]
                                v=v[np.isfinite(v)&(v>=lo)&(v<=hi)]
                                if len(v)>=30: rows.append([person,hour,sig,float(np.median(v))])
                        writer.writerows(rows);f.flush()
                        attempt.update(status="decoded" if rows else "excluded_no_valid_hours",hourly_rows=len(rows),channels=selected)
            except Exception as exc: attempt.update(status="failed",error=type(exc).__name__+": "+str(exc)[:500])
            finally:
                log.write(json.dumps(attempt)+"\n");log.flush();time.sleep(a.delay)
            if attempt.get("status")=="failed" and re.search(r"\b(429|403|503)\b",attempt.get("error","")):
                meta["stopped_early"]="server rate/access response";break
    for name in ["hourly.csv","attempts.jsonl"]:
        meta[name+"_sha256"]=hashlib.sha256((a.out/name).read_bytes()).hexdigest()
    (a.out/"manifest.json").write_text(json.dumps(meta,indent=2)+"\n")
if __name__=="__main__": main()
