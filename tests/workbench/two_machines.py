"""Manual synthetic exercises between a Mac and a dedicated Linux preview via one pinned SSH stream.

Use only installed test checkouts. The v1 path must be an unmodified prior
checkout named baseline. Only temporary homes see fixture messages. Both
consent and models are simulated, the transport and project tests are real.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import subprocess
import sys
import time

from device_preview import PREVIEW

SSH = ["/usr/bin/ssh","-T","-oBatchMode=yes","-oStrictHostKeyChecking=yes",
       "-oClearAllForwardings=yes","-oForwardAgent=no","-oForwardX11=no","-oPermitLocalCommand=no",
       "-oControlPath=none","-oConnectTimeout=12","-oServerAliveInterval=10","-oServerAliveCountMax=2"]


class Remote:
    def __init__(self, cmd, cleanup):
        self.proc=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,bufsize=0)
        cleanup.callback(self.close)
        self.identity=self.get()

    def get(self):
        with selectors.DefaultSelector() as waiter:
            waiter.register(self.proc.stdout,selectors.EVENT_READ)
            if not waiter.select(65):
                raise TimeoutError("No preview result")
        line=self.proc.stdout.readline(32768)
        if not line.endswith(b"\n"):
            raise RuntimeError("Preview exited before replying")
        return json.loads(line)

    def __call__(self,*packet):
        self.proc.stdin.write((json.dumps(packet)+"\n").encode())
        return self.get()

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=45)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                self.proc.wait(timeout=8)
                raise
        self.proc.stdout.close()
        if self.proc.returncode:
            raise RuntimeError("Preview exit %s" % self.proc.returncode)


def check(name,value=None):
    print("PASS",name,json.dumps(value,sort_keys=True,ensure_ascii=False) if value is not None else "",flush=True)


def wait(fn,condition=bool,timeout=75):
    end=time.monotonic()+timeout
    while True:
        last=fn()
        if condition(last):
            return last
        if time.monotonic()>end:
            raise AssertionError(("preview wait timeout",last))
        time.sleep(.5)


def legacy(mac,linux):
    for src,dst in [(mac,linux),(linux,mac)]:
        ref=src("file_post")
        wait(lambda:dst("file_claim"))
        wait(lambda:src("status"),lambda data:data["file"].get("out")=="done")
        receipt=src("file_approve")
        assert receipt["run"]==ref["run_id"]
        wait(lambda:dst("status"),lambda data:data["file"].get("in")=="accept")
        check(src.identity["platform"]+" v1 file dispatch, verified pickup, verdict on both devices",receipt)


def direct(mac,linux):
    pairs=[(mac,linux),(linux,mac)]
    sent=[]
    for sender,_ in pairs:
        sent.append(sender("send",1))
    for receiver in (mac,linux):
        result=wait(lambda:receiver("status"),lambda data:data["rows"].get("in1",{}).get("delivered"))
        assert result["calls"]==[] and not result["rows"]["in1"]["seen"]
        receiver("note")
    for sender,_ in pairs:
        result=wait(lambda:sender("status"),lambda data:data["rows"]["out1"]["seen"])
        assert result["calls"]==[]
    check("both notes explicitly read with zero launches",sent)
    for index in (2,3):
        refs=[src("send",index) for src,_ in pairs]
        assert refs[0]["request"]==refs[1]["request"] and refs[0]["run_id"]!=refs[1]["run_id"]
        rid="out"+str(index)
        for i,(src,dst) in enumerate(pairs):
            res=wait(lambda:src("status"),lambda data:data["rows"][rid]["status"] in
                     ("complete","blocked","unknown","timeout","expired","cancelled"),100)
            row=res["rows"][rid]
            assert row["status"]=="complete" and not row["verdict"] and row["run"]==refs[i]["run_id"],res
            receipt=src("review",index)
            expected="in"+str(index)
            other=wait(lambda:dst("status"),lambda data:data["rows"][expected]["verdict"]=="accept")
            assert receipt["snapshot"]==other["rows"][expected]["snapshot"]==row["snapshot"]
            assert receipt["run"]==other["rows"][expected]["run"]
            if index==2:
                assert {item["runner"] for item in receipt["tests"]}=={"unittest","node"}
                assert all(t["total"]==1 and t["passed"]==1 for t in receipt["tests"])
                assert receipt["verification"]=="passed"
            check(src.identity["platform"]+" -> "+dst.identity["platform"]+" "+row["agent"],receipt)

def exercise(opt,case,*,capture=None):
    print("CASE",case,time.strftime("%Y-%m-%dT%H:%M:%S%z"),"synthetic owner & executor",flush=True)
    linux_edition="baseline" if case.endswith("1") else "new"
    mac_edition=str(opt.baseline) if case.startswith("1") else "new"
    cmd=('cd "$HOME/'+opt.preview+'/imports/'+opt.build+'" && '
         'exec /usr/bin/python3 -I -B tests/workbench/device_preview.py linux '+linux_edition)
    with contextlib.ExitStack() as cleanup:
        linux=Remote([*SSH,"--",opt.host,cmd],cleanup)
        mac=Remote([sys.executable,"-I","-B",str(Path(__file__).with_name("device_preview.py")),"mac",mac_edition],cleanup)
        for endpoint,digit in zip([mac,linux],case):
            about=endpoint.identity
            assert about["version"].startswith(digit+".")
            check("preview on "+about["platform"],{k:v for k,v in about.items() if k in ("python","id","version")})
        session=secrets.token_hex(32)
        linux("pair",mac.identity["id"],session)
        mac("pair",linux.identity["id"],session,opt.host,linux.identity["folder"])
        del session
        mac("dial")
        cleanup.callback(mac,"disconnect")
        for node in (mac,linux):
            wait(lambda:node("status"),lambda data:data["ready" if case=="22" else "online"],65)
        check("authenticated stream for both directions")
        if case=="22":
            direct(mac,linux)
            mac("disconnect")
            wait(lambda:mac("status"),lambda data:not data["online"])
            mac("dial")
            wait(lambda:mac("status"),lambda data:data["ready"])
            for node in (mac,linux):
                result=node("status")
                assert result["calls"]==["task","question"] and result["unchanged"]
                assert len(result["rows"])==6 and result["simulated"]==8
            check("duplicate submit, reconnect, no new launches, original repos unchanged")
            if capture:
                capture(mac("receipt"),linux("receipt"))
        else:
            for node,digit in zip([mac,linux],case):
                if digit=="2":
                    check("old endpoint refused",node("legacy"))
        legacy(mac,linux)
        for node in (mac,linux):
            result=node("status")
            assert result["unchanged"] and (case=="22" or not result["calls"] and result["simulated"]==0)
        check("no model credits, no project writes")
    check("closed temporary peers "+case)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--host",required=True)
    parser.add_argument("--preview",required=True)
    parser.add_argument("--build",required=True)
    parser.add_argument("--baseline",required=True,type=Path)
    parser.add_argument("cases",nargs="+",choices=["22","21","12","11"])
    opt=parser.parse_args()
    run(opt)


def run(opt,*,capture=None):
    if not __debug__:
        raise SystemExit("Assertions required")
    assert sys.platform=="darwin" and re.fullmatch(PREVIEW,opt.preview)
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}",opt.host)
    assert re.fullmatch("[a-zA-Z0-9_-]{1,34}",opt.build)
    opt.baseline=opt.baseline.resolve(strict=True)
    assert opt.baseline.name=="baseline" and (opt.baseline/"src/collab/peer_link.py").is_file()
    for case in opt.cases:
        assert case in ("22","21","12","11")
        exercise(opt,case,capture=capture)


if __name__=="__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    main()
