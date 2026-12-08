"""Experimental whole-letter overlap joins. NumPy required.
No synthetic connector is inserted: the pair's original middle is retained.
"""
import numpy as np
import math
from functools import lru_cache

# Restrict automatic overlap to body-only shared letters, whose identity can
# be checked from a single continuous body. Detached marks remain untouched.
SAFE=set('аегилмнопрстшьыч')-set('р')
TRACE=[]

def body_clearance(a,b):
    # Compare horizontal ink extents in common mid-body height bands.
    gaps=[]
    for y in range(-400,-99,50):
        l=a[np.abs(a[:,1]-y)<=35,0]; r=b[np.abs(b[:,1]-y)<=35,0]
        if len(l) and len(r):gaps.append(float(r.min()-l.max()))
    return float(np.sort(gaps)[1]) if len(gaps)>=3 else None


def arc(p):
    p=np.asarray(p,dtype=float); ds=np.r_[0,np.cumsum(np.linalg.norm(np.diff(p,axis=0),axis=1))]
    keep=np.r_[True,np.diff(ds)>1e-6];return p[keep],ds[keep]

def sample(p,s,t):
    return np.stack([np.interp(t,s,p[:,i]) for i in range(2)],axis=-1)

def geometry(p):
    p,s=arc(p)
    if len(p)<2:return p,s
    return p,s

def windows(p,side,length,width):
    p,s=geometry(p)
    if len(p)<2:return None
    # Match a substantial part of a shared letter, not a local tangent.
    starts=[];ends=[];curves=[]
    for skip in np.arange(0,min(400,length*.28)+1,55):
        for size in np.linspace(length*.58,length*1.03,7):
            a,b=(skip,skip+size) if side=='head' else (s[-1]-skip-size,s[-1]-skip)
            if a<0 or b>s[-1]:continue
            q=sample(p,s,np.linspace(a,b,24))
            if np.ptp(q[:,1])<285 or np.ptp(q[:,0])<max(100,width*.35) or np.ptp(q[:,0])>width*1.45:continue
            # Prevent a window from drifting into the other letter.
            if side=='head' and q[:,0].max()>p[:,0].min()+width*1.45:continue
            if side=='tail' and q[:,0].min()<p[:,0].max()-width*1.45:continue
            starts.append(a);ends.append(b);curves.append(q)
    if not curves:return None
    return p,s,np.asarray(starts),np.asarray(ends),np.asarray(curves)

def match(a,b):
    if a is None or b is None:return None
    ap,as_,aa,ab,A=a;bp,bs,ba,bb,B=b
    # The common letter remains on the same baseline; only X translation.
    diff=A[:,None,:,:]-B[None,:,:,:]; dx=diff[:,:,:,0].mean(axis=-1)
    diff[:,:,:,0]-=dx[:,:,None]
    rms=np.sqrt(np.mean(np.sum(diff**2,axis=-1),axis=-1))
    worst=np.max(np.linalg.norm(diff,axis=-1),axis=-1)
    # Prefer broad matching intervals over incidental small coincidences.
    cost=rms+.12*worst-0.012*((ab-aa)[:,None]+(bb-ba)[None,:])
    cost[(rms>68)|(worst>145)]=1e6
    i,j=np.unravel_index(cost.argmin(),cost.shape)
    if cost[i,j]>=1e6:return None
    return (float(cost[i,j]),float(rms[i,j]),float(dx[i,j]),float(aa[i]),float(ab[i]),float(ba[j]),float(bb[j]))

def splice(a,b,m):
    # Blend throughout the overlapping body: at the left endpoint exactly A,
    # at the right endpoint exactly B. All non-overlap trajectories retained.
    _,_,dx,a0,a1,b0,b1=m
    ap,as_=a[:2];bp,bs=b[:2];bp=bp+np.array([dx,0])
    t=np.linspace(0,1,max(20,int(max(a1-a0,b1-b0)/12)))
    w=t*t*(3-2*t)
    common=sample(ap,as_,a0+t*(a1-a0))*(1-w[:,None])+sample(bp,bs,b0+t*(b1-b0))*w[:,None]
    return np.concatenate([ap[as_<a0],common,bp[bs>b1]]), common

class Engine:
    def __init__(self,font,base):
        self.font=font;self.base=base;self.metrics={};self.bank={}
    def metric(self,ch):
        if ch not in self.metrics:
            vals=[]
            for v in self.font['glyphs'].get(ch,[]):
                f=self.base._prepare_form(ch,v);p,s=geometry(f['strokes'][f['entry_stroke']]);vals.append((s[-1],np.ptp(p[:,0])))
            self.metrics[ch]=np.median(vals,axis=0) if vals else (0,0)
        return self.metrics[ch]
    def candidates(self,key):
        if key not in self.bank:
            raw=self.font['contextual_fragments'].get(key,[])+self.font['ligatures'].get(key,[])
            preferred=self.font['composition_policy'].get('reviewed_pair_sources',{}).get(key)
            if preferred:raw=[v for v in raw if v.get('source_file') in preferred] or raw
            result=[]
            for v in raw:
                if v.get('layout_excluded'):continue
                if any(c in 'бвдзруфцщ' for c in key) and not(v.get('natural_fragment') or v.get('body_band') or v.get('vertical_warp')):continue
                f=self.base._prepare_form(key,v)
                if f['entry_stroke']!=f['exit_stroke'] or len(f['strokes'])!=1:continue
                p=np.array(f['strokes'][f['entry_stroke']]);p[:,1]*=-1
                a=windows(p,'head',*self.metric(key[0]));b=windows(p,'tail',*self.metric(key[1]))
                if a is not None and b is not None:result.append((p,a,b,v))
            self.bank[key]=result
        return self.bank[key]
    def join(self,left,right,key,other=()):
        self.last_rejected_clearance=False
        if len(key)!=2 or not all(c in SAFE for c in key):return None
        A=windows(left,'tail',*self.metric(key[0]));B=windows(right,'head',*self.metric(key[1]))
        if A is None or B is None:return None
        options=[]
        for p,H,T,v in self.candidates(key):
            m=match(A,H);n=match(T,B)
            if m is None or n is None:continue
            # Pair prefix and suffix must not cross: preserve the entire real
            # inter-letter transition, between the two shared-letter overlaps.
            if m[6]+65>n[3]:continue
            shift=m[2]+n[2]
            if not -450<=shift<=180:continue
            # Keep source pair segment between the two overlap windows exactly.
            pp,ps=T[:2];bp,bs=B[:2]
            t=np.linspace(0,1,max(20,int(max(n[4]-n[3],n[6]-n[5])/12)))
            w=t*t*(3-2*t)
            tail=sample(pp,ps,n[3]+t*(n[4]-n[3]))*(1-w[:,None])+ (sample(bp,bs,n[5]+t*(n[6]-n[5]))+np.array([n[2],0]))*w[:,None]
            # Reconstruct prefix directly to avoid reparameterizing the pair.
            ap,as_=A[:2];hp,hs=H[:2];t0=np.linspace(0,1,max(20,int(max(m[4]-m[3],m[6]-m[5])/12)));w0=t0*t0*(3-2*t0)
            head=sample(ap,as_,m[3]+t0*(m[4]-m[3]))*(1-w0[:,None])+(sample(hp,hs,m[5]+t0*(m[6]-m[5]))+np.array([m[2],0]))*w0[:,None]
            center=pp[(ps>m[6])&(ps<n[3])]+np.array([m[2],0]);tail+=np.array([m[2],0]);suffix=bp[bs>n[6]]+np.array([shift,0]);prefix=ap[as_<m[3]]
            out=np.concatenate([prefix,head,center,tail,suffix]);changed=np.concatenate([head,center,tail])
            # Detect proper crossings with external strokes; do not reject
            # self intersections intrinsic to the two letters (loops).
            if any(self.base._bridge_crosses_ink(changed.tolist(),[st],35) for st in other):continue
            # Preserve unrelated body sections: no new proper crossing with
            # the untouched prefix or suffix, outside attachment neighborhoods.
            # Coarse samples keep the check bounded for dense tablet traces.
            external=[z[::max(1,len(z)//60)].tolist() for z in (prefix,suffix) if len(z)>2]
            if external and self.base._bridge_crosses_ink(changed[::max(1,len(changed)//100)].tolist(),external,65):continue
            gap=body_clearance(head,tail)
            if gap is not None and gap<60:
                self.last_rejected_clearance=True;continue
            score=m[0]+n[0]+abs(shift)*.045
            options.append((score,out,shift,changed,m,n,v,gap))
        if not options:return None
        score,out,shift,changed,m,n,v,gap=min(options,key=lambda o:o[0]);return out.tolist(),shift,changed.tolist(),{'pair':key,'rms':[m[1],n[1]],'shift':shift,'source':v.get('source_file'),'source_path_indices':v.get('source_path_indices'),'body_clearance':gap,'changed_length':float(np.linalg.norm(np.diff(changed,axis=0),axis=1).sum())}

def derive_triples(key,font,base,metric,initial_allowed):
    """Compose two source pairs over a single shared letter, not a new bridge."""
    if len(key)!=3 or key[1] not in SAFE:return []
    def bank(k):
        raw=font['contextual_fragments'].get(k,[])+font['ligatures'].get(k,[])
        preferred=font['composition_policy'].get('reviewed_pair_sources',{}).get(k)
        if preferred:raw=[v for v in raw if v.get('source_file') in preferred] or raw
        return [v for v in raw if not v.get('layout_excluded') and (not any(c in 'бвдзруфцщ' for c in k) or v.get('natural_fragment') or v.get('body_band') or v.get('vertical_warp'))]
    opts=[]
    for va in bank(key[:2]):
        a=base._prepare_form(key[:2],va); ai=a['exit_stroke']; P=np.asarray(a['strokes'][ai],float)*[1,-1];A=windows(P,'tail',*metric(key[1]))
        if A is None:continue
        for vb in bank(key[1:]):
            b=base._prepare_form(key[1:],vb);bi=b['entry_stroke'];Q=np.asarray(b['strokes'][bi],float)*[1,-1];B=windows(Q,'head',*metric(key[1]));m=match(A,B)
            if m is None or m[1]>45 or m[3]<300 or B[1][-1]-m[6]<180:continue
            # A matching interval must be in the actual common letter rather than a nearby look-alike.
            if m[4]-m[3]<.65*metric(key[1])[0] or m[6]-m[5]<.65*metric(key[1])[0]:continue
            joined,common=splice(A,B,m);dx=m[2]
            # Keep all independent original strokes of both pairs. Reject new
            # crossings through the overlap with unrelated detached strokes.
            other_a=[np.asarray(st,float)*[1,-1] for i,st in enumerate(a['strokes']) if i!=ai]
            other_b=[np.asarray(st,float)*[1,-1]+[dx,0] for i,st in enumerate(b['strokes']) if i!=bi]
            if any(base._bridge_crosses_ink(common.tolist(),[st.tolist()],40) for st in other_a+other_b):continue
            strokes=[];index_a={};index_b={}
            for i,st in enumerate(a['strokes']):
                index_a[i]=len(strokes);strokes.append((joined*[1,-1]).tolist() if i==ai else st)
            index_b[bi]=index_a[ai]
            for i,st in enumerate(b['strokes']):
                if i==bi:continue
                index_b[i]=len(strokes);strokes.append([(x+dx,y) for x,y in st])
            # Retain geometry only if total body widths stay plausible.
            width=max(x for st in strokes for x,y in st)-min(x for st in strokes for x,y in st)
            wa=np.ptp(P[:,0]);wb=np.ptp(Q[:,0]);wl=metric(key[1])[1]
            if not .75*(wa+wb-wl)<=width<=1.3*(wa+wb-wl):continue
            src=[(v.get('source_file'),v.get('source_path_indices')) for v in (va,vb)]
            v=dict(strokes=strokes,advance=max(x for st in strokes for x,y in st)+70,entry_stroke=index_a[a['entry_stroke']],exit_stroke=index_b[b['exit_stroke']],natural_fragment=True,composition_active=True,compatibility_plan=True,derived_pair_keys=[key[:2],key[1:]],source_components=src,initial_allowed=initial_allowed(key[:2],va),overlap_rms=m[1])
            opts.append((m[0],v))
    return [v for _,v in sorted(opts,key=lambda x:x[0])[:5]]
