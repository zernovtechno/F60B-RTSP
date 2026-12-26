import socket, struct, sys, time
sys.path.insert(0, "test")
from rtsp_client_test import depack
HOST="127.0.0.1"; PORT=8554
def one(i):
    c=socket.create_connection((HOST,PORT),timeout=5); f=c.makefile("rwb")
    def req(cs,m,u,ex=()):
        s="%s %s RTSP/1.0\r\nCSeq: %d\r\n"%(m,u,cs)+"".join(h+"\r\n" for h in ex)+"\r\n"
        f.write(s.encode()); f.flush(); st=f.readline().decode(); hd={}
        while True:
            l=f.readline().decode()
            if l in ("\r\n","\n",""): break
            k,_,v=l.partition(":"); hd[k.strip().lower()]=v.strip()
        b=f.read(int(hd["content-length"])) if "content-length" in hd else b""
        return st,hd,b
    st,h,_=req(1,"DESCRIBE","rtsp://%s:%d/live"%(HOST,PORT)); assert "200" in st
    u=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); u.bind(("127.0.0.1",0)); u.settimeout(5); cp=u.getsockname()[1]
    st,h,_=req(2,"SETUP","rtsp://%s:%d/live/track1"%(HOST,PORT),["Transport: RTP/AVP;unicast;client_port=%d-%d"%(cp,cp+1)]); assert "200" in st
    st,h,_=req(3,"PLAY","rtsp://%s:%d/live"%(HOST,PORT),["Session: "+h["session"]]); assert "200" in st
    pk=[]; marks=0
    while marks<8:
        d,_=u.recvfrom(65535); marks+=d[1]>>7; pk.append((d[1]>>7, struct.unpack(">I",d[4:8])[0], d[12:]))
    aus=depack(pk); assert len(aus)==8
    req(4,"TEARDOWN","rtsp://%s:%d/live"%(HOST,PORT),["Session: "+h["session"]])
    f.close(); c.close(); u.close()
for i in range(int(sys.argv[1]) if len(sys.argv)>1 else 30):
    one(i)
print("soak done")
