"""Speech to text of the meeting worker (meet/worker.py): Whisper large-v3-turbo on the graphics card (DirectML), one
piece of up to 30 s at a time. Runs in the meeting folder's own Python, not in Jarvis's: onnxruntime-directml and
Jarvis's onnxruntime cannot share one. The process has the lowest priorities, so games and other work go first."""
import numpy as np, onnxruntime as ort
import ctypes, json, time
def low_priority():
    k=ctypes.windll.kernel32; k.GetCurrentProcess.restype=ctypes.c_void_p; h=ctypes.c_void_p(k.GetCurrentProcess())
    a=k.SetPriorityClass(h,0x4000)                                         # CPU: below normal
    b=ctypes.windll.gdi32.D3DKMTSetProcessSchedulingPriorityClass(h,0)     # GPU: idle
    return bool(a), b
def mel_filters(n=128,sr=16000,nfft=400):
    f2m=lambda f: np.where(f<1000,f*3/200,15+np.log(np.maximum(f,1e-9)/1000)*27/np.log(6.4))
    m2f=lambda m: np.where(m<15,m*200/3,1000*np.exp((m-15)*np.log(6.4)/27))
    p=m2f(np.linspace(f2m(np.array(0.)),f2m(np.array(sr/2)),n+2)); f=np.linspace(0,sr/2,nfft//2+1)
    d=np.diff(p); r=p[:,None]-f[None]
    w=np.maximum(0,np.minimum(-r[:-2]/d[:-1,None],r[2:]/d[1:,None])); return w*(2/(p[2:]-p[:-2]))[:,None]
MF=mel_filters(); WIN=np.hanning(401)[:-1]
def mel(a):
    a=np.pad(a[:480000],(0,max(0,480000-len(a)))); a=np.pad(a,200,mode="reflect")
    fr=np.lib.stride_tricks.sliding_window_view(a,400)[::160][:3000]*WIN
    s=np.log10(np.maximum(MF@(np.abs(np.fft.rfft(fr))**2).T,1e-10)); s=np.maximum(s,s.max()-8); return (s+4)/4
class Turbo:
    def __init__(self,d="model"):
        o=ort.SessionOptions(); o.enable_mem_pattern=False; o.intra_op_num_threads=2
        o.log_severity_level=3
        o.add_session_config_entry("session.intra_op.allow_spinning","0")
        P=["DmlExecutionProvider","CPUExecutionProvider"]; S=lambda n: ort.InferenceSession(f"{d}/onnx/{n}_fp16.onnx",o,providers=P)
        self.e,self.d,self.p=S("encoder_model"),S("decoder_model"),S("decoder_with_past_model")
        j=json.load(open(f"{d}/tokenizer.json",encoding="utf-8")); v=dict(j["model"]["vocab"]); v.update({x["content"]:x["id"] for x in j["added_tokens"]}); i=v.__getitem__
        self.sp={x["id"] for x in j["added_tokens"]}; self.inv={b:a for a,b in v.items()}
        b=[*range(33,127),*range(161,173),*range(174,256)]; c=b[:]+[256+n for n in range(256-len(b))]; b+=[n for n in range(256) if n not in b]; self.u={chr(y):x for x,y in zip(b,c)}
        self.pre=[i("<|startoftranscript|>"),i("<|tr|>"),i("<|transcribe|>"),i("<|notimestamps|>")]; self.eot=i("<|endoftext|>")
        self.v=v; self.base=self.pre; self.prev=i('<|startofprev|>')
        self.f=np.float16 if "16" in self.e.get_inputs()[0].type else np.float32
        self.df=np.float16 if "16" in self.d.get_inputs()[-1].type else np.float32
        self.pin=[x.name for x in self.p.get_inputs()]; self.on=[x.name for x in self.d.get_outputs()]; self.pn=[x.name for x in self.p.get_outputs()]
    def words(self,text):
        """Names to expect; given to the model as earlier context."""
        r={b:a for a,b in self.u.items()}; t="".join(r[b] for b in (" "+text).encode()); ids=[]
        while t:
            n=next(k for k in range(min(len(t),30),0,-1) if t[:k] in self.v); ids.append(self.v[t[:n]]); t=t[n:]
        self.pre=[self.prev,*ids,*self.base]
    def __call__(self,a):
        t0=time.perf_counter(); h=self.e.run(None,{self.e.get_inputs()[0].name:mel(a)[None].astype(self.f)})[0]; t1=time.perf_counter()
        r=dict(zip(self.on,self.d.run(None,{"input_ids":np.array([self.pre],np.int64),"encoder_hidden_states":h.astype(self.df)})))
        kv={k.replace("present","past_key_values"):v for k,v in r.items() if k!="logits"}; ids=[]
        n=int(r["logits"][0,-1].argmax())
        while n!=self.eot and len(ids)<220:
            ids.append(n); q={"input_ids":np.array([[n]],np.int64),**kv}
            r=dict(zip(self.pn,self.p.run(None,{k:q[k] for k in self.pin if k in q})))
            kv.update({k.replace("present","past_key_values"):v for k,v in r.items() if k!="logits"}); n=int(r["logits"][0,-1].argmax())
        return bytes(self.u[c] for n in ids if n not in self.sp for c in self.inv[n]).decode("utf-8","replace").strip(),t1-t0,time.perf_counter()-t1
