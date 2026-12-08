"""Experimental source-pair lattice: join through the COMMON LETTER, not a bridge.
Source transitions are retained. Multi-stroke pairs retain the source pen lifts.
"""
import numpy as np
from scipy.spatial import cKDTree
from dataclasses import dataclass

# The shared letter must keep its own stems, rather than borrowing a similar
# neighbouring vertical. ж and н need this just as much as и/ш/т.
STEM_COUNTS={'и':2,'ш':3,'т':3,'щ':3,'й':2,'ж':3}
# Reviewed ambiguous interfaces, not word substitutions. Prefer a single
# recorded body rather than a destructive blend at these pair boundaries.
PROTECTED_INTERFACES=frozenset({('рж','же'),('рд','да'),('ор','ро'),('ад','да')})

@dataclass
class Form:
    key: str
    ident: str
    paths: list
    arcs: list
    cost: float
    source: object
    bounds: tuple
    natural: bool
    initial: bool


def arc(st):
    p=np.asarray(st,float); s=np.r_[0,np.cumsum(np.linalg.norm(np.diff(p,axis=0),axis=1))]
    keep=np.r_[True,np.diff(s)>1e-6]; return p[keep],s[keep]

def sample(p,s,t):
    return np.stack([np.interp(t,s,p[:,j]) for j in (0,1)],axis=-1)

def section(p,s,a,b):
    if b<=a+1e-6:return np.empty((0,2))
    return np.vstack((sample(p,s,[a]),p[(s>a)&(s<b)],sample(p,s,[b])))

class Engine:
    def __init__(self,font,hw,recovery=False):
        self.font=font; self.hw=hw; self.recovery=recovery; self.recovery_engine=None; self.banks={};self.win_cache={};self.match_cache={};self.metrics={};self.trace=[];self.landmarks={}
        from .source_integrity import Integrity
        self.integrity=Integrity();self.integrity_enabled=bool(getattr(hw,'BODY_SCALE_ENABLED',False) and font.get('source_integrity_policy',{}).get('enabled'))
    def stem_count(self,ch):
        return ({'ы':2,'м':2,'н':2,'а':2,'п':2}.get(ch) if self.integrity_enabled and ch in 'ымнап' else STEM_COUNTS.get(ch))
    def metric(self,ch):
        if ch not in self.metrics:
            vals=[]
            for v in self.font.get('clean_glyphs',{}).get(ch,[]) or self.font['glyphs'].get(ch,[]):
                f=self.hw._prepare_form(ch,v); paths=[arc(st) for st in f['strokes']]; allp=np.concatenate([p for p,s in paths]);
                vals.append((np.ptp(allp[:,0]),max(s[-1] for p,s in paths)))
            self.metrics[ch]=np.median(vals,axis=0) if vals else (450.,1200.)
        return self.metrics[ch]
    def forms(self,key,first=False,last=False):
        tag=(key,first,last)
        if tag in self.banks:return self.banks[tag]
        if len(key)==1: raw=self.font.get('clean_glyphs',{}).get(key,[]) or self.font['glyphs'].get(key,[])
        else:raw=self.font.get('contextual_fragments',{}).get(key,[])+self.font['ligatures'].get(key,[])
        if self.recovery:
            # Keep original coordinates in the JSON. These are opt-in writing-band
            # calibrations estimated from the visible bowls, not ascender bounds.
            bands={'ов':[(0,400),(0,505),(0,410)],
                   'во':[(0,390),(0,485),(0,472)],
                   'бо':[(0,410),(0,425),(0,510),(0,430)],
                   'ав':[(0,405),(0,315),(0,360)]}
            if key in bands:
                for src,band in zip(self.font['ligatures'].get(key,[]),bands[key]):
                    v=dict(src,body_band=band,chain_recalibrated=True)
                    if key=='бо':
                        v.pop('layout_excluded',None);v['entry_stroke']=0;v['exit_stroke']=1
                    raw=raw+[v]
            # Terminal й uses an intact body from a real pair ending in и,
            # plus an intact detached breve from a real ой sample.
            if last and key in ('ий','ый') and not raw:
                base=key[0]+'и'
                for src in self.font['ligatures'].get(base,[]):
                    f=self.hw._prepare_form(base,src)
                    p,s=arc(f['strokes'][f['exit_stroke']]); width,length=self.metric('и')
                    q=section(p,s,max(0,s[-1]-length),s[-1]); center=(q[:,0].min()+q[:,0].max())/2
                    for accent in self.font['contextual_fragments'].get('ой',[])[:6]:
                        a=self.hw._prepare_form('ой',accent); mark=np.array(a['strokes'][1]); mark=mark+[center-(mark[:,0].min()+mark[:,0].max())/2,0]
                        v=dict(src,strokes=f['strokes']+[mark.tolist()],natural_fragment=True,chain_derived=base,chain_accent_source=(accent.get('source_file'),accent.get('source_path_indices')),body_band=[0,500],advance=f['advance'])
                        raw=raw+[v]
        preferred=self.font.get('composition_policy',{}).get('reviewed_pair_sources',{}).get(key,[])
        result=[]
        for i,v in enumerate(raw):
            if v.get('layout_excluded'):continue
            if key=='р' and v.get('source_file')=='board-export-1796591563190.svg' and v.get('source_path_indices')==[234,235]:continue
            f=self.hw._prepare_form(key,v);f['_form_id']=f'chain:{key}:{i}'
            if self.recovery and v.get('chain_recalibrated'):
                # Preserve writing band; avoid magnifying upper loops when the
                # original pair's body was small relative to its ascender.
                top=max(y for st in f['strokes'] for x,y in st)
                if top>1100:
                    f['strokes']=[[(x,500+(y-500)*600/(top-500) if y>500 else y) for x,y in st] for st in f['strokes']]

            initial=self.hw._word_start_allowed(key,f) or (key=='за' and bool(v.get('body_band')))
            f=self.hw._boundary_form(key,f,first,last)
            ps=[arc(st) for st in f['strokes'] if len(st)>1];ps=[(p,s) for p,s in ps if len(p)>1]
            if not ps:continue
            paths=[p for p,s in ps];pts=np.concatenate(paths);lo,hi=pts[:,0].min(),pts[:,0].max()
            cost=.2*self.hw._form_cost(key,f)+(0 if v.get('natural_fragment') or v.get('clean_alphabet') else .20)
            if preferred and v.get('source_file') not in preferred:cost+=1.2
            if first and not initial:cost+=.3
            if v.get('chain_recalibrated'):cost+=.15
            if v.get('chain_derived'):cost+=.2
            if any(c in 'бвдзруфцщ' for c in key) and not(v.get('natural_fragment') or v.get('body_band') or v.get('vertical_warp') or v.get('clean_alphabet')):cost+=.8
            result.append(Form(key,f'{key}:{i}:{int(first)}{int(last)}',paths,ps,cost,(v.get('source_file'),v.get('source_path_indices'),{'derived':v.get('chain_derived'),'accent':v.get('chain_accent_source'),'recalibrated':bool(v.get('chain_recalibrated'))}) if (v.get('chain_derived') or v.get('chain_recalibrated')) else (v.get('source_file'),v.get('source_path_indices')), (float(lo),float(hi)),bool(v.get('natural_fragment')),bool(initial)))
        if self.integrity_enabled and key=='б':
            closed=[f for f in result if self.integrity.witnesses(f,'head','б')['loop'] is not None]
            if closed:
                for f in result:
                    if self.integrity.witnesses(f,'head','б')['loop'] is None:f.cost+=2.
        result.sort(key=lambda f:f.cost);self.banks[tag]=result[:12];return self.banks[tag]
    def windows(self,f,side,ch):
        tag=(f.ident,side,ch)
        if tag in self.win_cache:return self.win_cache[tag]
        width,length=self.metric(ch); width=max(210,width);length=max(400,length)
        lo,hi=f.bounds;out=[];features=[];N=20
        # All original pen strokes are candidates, including the two parts of к.
        for i,(p,s) in enumerate(f.arcs):
            L=s[-1]
            if L<180:continue
            step=max(38,length/24)
            for size in np.unique(np.clip(np.array([.30,.42,.55,.69,.83])*length,190,L)):
                if size>L+1e-6:continue
                for a in np.unique(np.r_[np.arange(0,L-size+.001,step),L-size]):
                    b=a+size;q=sample(p,s,np.linspace(a,b,N));xmin,xmax=q[:,0].min(),q[:,0].max()
                    if side=='head' and (xmax>lo+1.30*width or xmin>lo+.75*width):continue
                    if side=='tail' and (xmin<hi-1.30*width or xmax<hi-.75*width):continue
                    if np.ptp(q[:,1])<120 and np.ptp(q[:,0])<170:continue
                    # Matching only a straight stroke is ambiguous; use broader windows.
                    d=q[-1]-q[0];chord=np.linalg.norm(d)
                    if size<.48*length and chord>size*.96:continue
                    z=q.copy();z[:,0]-=q[:,0].mean()
                    out.append((i,float(a),float(b),q));features.append(z.ravel())
        ans=(out,np.array(features));self.win_cache[tag]=ans;return ans
    # Repeated cursive stems are not interchangeable. Use ordinal landmarks.
    def downstrokes(self,f):
        if f.ident in self.landmarks:return self.landmarks[f.ident]
        out=[]
        from scipy.signal import find_peaks
        for i,(p,s) in enumerate(f.arcs):
            grid=np.unique(np.r_[np.arange(0,s[-1],10),s[-1]])
            y=sample(p,s,grid)[:,1]
            highs=find_peaks(y,prominence=85)[0];lows=find_peaks(-y,prominence=85)[0]
            extrema=sorted([(j,1) for j in highs]+[(j,-1) for j in lows]+[(0,1),(len(y)-1,-1)])
            peak=None
            for j,kind in extrema:
                if kind==1:
                    if peak is None or y[j]>y[peak]:peak=j
                elif peak is not None:
                    if y[peak]-y[j]>=145 and y[peak]>=250 and y[j]<=300:
                        mid=(y[peak]+y[j])/2
                        k=peak+int(np.argmin(abs(y[peak:j+1]-mid)))
                        out.append((i,float(grid[k])))
                    peak=None
        self.landmarks[f.ident]=out;return out
    def ordinal_compatible(self,A,B,ch,u,v):
        n=self.stem_count(ch)
        if n is None:return True
        aa=self.downstrokes(A);bb=self.downstrokes(B)
        if len(aa)<n or len(bb)<n:return False
        aa=aa[-n:];bb=bb[:n]
        ai,a0,a1,_=u;bi,b0,b1,_=v
        pa=sum(x<(ai,a0) for x in aa);pb=sum(x<(bi,b0) for x in bb)
        qa=sum(x<=(ai,a1) for x in aa);qb=sum(x<=(bi,b1) for x in bb)
        if pa!=pb or qa!=qb or qa<=pa:return False
        for k in range(pa,qa):
            x,y=aa[k],bb[k]
            if x[0]!=ai or y[0]!=bi:return False
            if abs((x[1]-a0)/(a1-a0)-(y[1]-b0)/(b1-b0))>.22:return False
        return True
    def matches(self,A,B,ch):
        tag=(A.ident,B.ident,ch)
        if tag in self.match_cache:return self.match_cache[tag]
        aw,af=self.windows(A,'tail',ch);bw,bf=self.windows(B,'head',ch)
        if not len(aw) or not len(bw):self.match_cache[tag]=[];return []
        tree=cKDTree(bf);dist,ids=tree.query(af,k=min(12 if self.stem_count(ch) is not None else 4,len(bw)))
        if dist.ndim==1:dist=dist[:,None];ids=ids[:,None]
        width,length=self.metric(ch);opts=[]
        for i,j in zip(*np.where(dist<78*np.sqrt(20))):
            u=aw[i];v=bw[ids[i,j]];ai,a0,a1,P=u;bi,b0,b1,Q=v
            if not self.ordinal_compatible(A,B,ch,u,v):continue
            if self.integrity_enabled and not self.integrity.window_compatible(A,B,ch,P,Q):continue
            dx=float((P[:,0]-Q[:,0]).mean());D=P-Q-[dx,0];rms=float(np.sqrt(np.mean(np.sum(D*D,axis=1))));worst=float(np.max(np.linalg.norm(D,axis=1)))
            if worst>150 or abs((a1-a0)-(b1-b0))>.35*max(a1-a0,b1-b0):continue
            if len(A.key)==2 and dx+B.bounds[0]-A.bounds[0]<max(90,.20*(A.bounds[1]-A.bounds[0])):continue
            if len(B.key)==2 and dx+B.bounds[1]-A.bounds[1]<max(90,.17*(B.bounds[1]-B.bounds[0])):continue
            if len(A.key)==2 and len(B.key)==2 and dx+B.bounds[0]-A.bounds[1]>-max(65,width*.18):continue
            # A and B must share the same direction at the ends of the overlap.
            tang=[]
            for x,y in [(P[2]-P[0],Q[2]-Q[0]),(P[-1]-P[-3],Q[-1]-Q[-3])]:
                tang.append(float(np.dot(x,y)/(np.linalg.norm(x)*np.linalg.norm(y)+1e-9)))
            if min(tang)<.25:continue
            # Discourage tiny ambiguous matches and mismatched detached branches.
            span=min(a1-a0,b1-b0);score=rms/45+.28*worst/100+.40*(2-sum(tang))+.65*max(0,1-span/max(300,.60*length))
            if ch=='к' and ai!=len(A.arcs)-1:score+=1.2
            opts.append((score,ai,a0,a1,bi,b0,b1,dx,rms))
        opts.sort(key=lambda x:x[0]);best=[]
        for m in opts:
            if any(m[1]==p[1] and m[4]==p[4] and abs(m[2]-p[2])<100 and abs(m[5]-p[5])<100 for p in best):continue
            best.append(m)
            if len(best)>=4:break
        self.match_cache[tag]=best;return best
    def assemble(self,forms,seams):
        out=[];offset=0.;diag=[];cores=[]
        for i,f in enumerate(forms):
            prev=seams[i-1] if i else None;nxt=seams[i] if i<len(seams) else None
            if prev is not None:offset+=prev[7]
            start=(prev[4],prev[6]) if prev is not None else (0,0.)
            end=(nxt[1],nxt[2]) if nxt is not None else (len(f.arcs)-1,f.arcs[-1][1][-1])
            if start>end:return None
            # Record the surviving source portion (not the blended overlap).
            cores.append({"key":f.key,"form":f.ident,"start":list(start),"end":list(end),"offset":offset,"length":float(sum(max(0.,(end[1] if j==end[0] else f.arcs[j][1][-1])-(start[1] if j==start[0] else 0.)) for j in range(start[0],end[0]+1)))})
            for j in range(start[0],end[0]+1):
                p,s=f.arcs[j];seg=section(p,s,start[1] if j==start[0] else 0.,end[1] if j==end[0] else s[-1]);seg=seg+[offset,0]
                if not len(seg):continue
                if j==start[0] and prev is not None and out and np.linalg.norm(out[-1][-1]-seg[0])<1e-4:out[-1]=np.vstack((out[-1],seg[1:]))
                else:out.append(seg)
            if nxt is not None:
                _,ai,a0,a1,bi,b0,b1,dx,rms=nxt;A,AS=f.arcs[ai];B,BS=forms[i+1].arcs[bi]
                ch=f.key[-1];n=self.stem_count(ch)
                ordinal=None
                if n:
                    aa=self.downstrokes(f)[-n:];bb=self.downstrokes(forms[i+1])[:n]
                    following=seams[i+1] if i+1<len(seams) else None
                    next_end=(following[1],following[2]) if following else (len(forms[i+1].arcs)-1,forms[i+1].arcs[-1][1][-1])
                    # Even a correct central match is not enough if an adjacent
                    # splice deletes a stem before or after it.
                    if any(q<start for q in aa if q<(ai,a0)):return None
                    if any(q>next_end for q in bb if q>(bi,b1)):return None
                    ordinal={'expected':n,'left_before':sum(q<(ai,a0) for q in aa),'right_before':sum(q<(bi,b0) for q in bb),'matched':sum((ai,a0)<=q<=(ai,a1) for q in aa),'right_after':sum(q>(bi,b1) for q in bb)}
                t=np.linspace(0,1,max(20,int(max(a1-a0,b1-b0)/12)));w=(t*t*(3-2*t))[:,None]
                common=sample(A,AS,a0+t*(a1-a0))*(1-w)+(sample(B,BS,b0+t*(b1-b0))+[dx,0])*w;common+=[offset,0]
                if out and np.linalg.norm(out[-1][-1]-common[0])<1e-4:out[-1]=np.vstack((out[-1],common[1:]))
                else:out.append(common)
                diag.append({'shared':f.key[-1],'left':f.ident,'right':forms[i+1].ident,'rms':round(rms,2),'source_left':f.source,'source_right':forms[i+1].source})
                if ordinal:diag[-1]['stem_alignment']=ordinal
        if forms[0].key=='р' and len(forms)>1 and len(forms[0].paths)==2:
            if len(out)<2 or cKDTree(out[0]).query(out[1])[0].min()>12:return None
        if self.integrity_enabled and not self.integrity.validate(forms,seams,out):return None
        return [p.tolist() for p in out if len(p)>1],diag,cores
    def chain(self,word,first=True,last=True):
        if len(word)<2:return None
        banks=[self.forms(word[i:i+2],first and i==0,last and i==len(word)-2) for i in range(len(word)-1)]
        if not all(banks):return None
        states=[]
        for f in banks[0]:
            if first and not f.initial:
                for g in self.forms(word[0],True,False):
                    for m in self.matches(g,f,word[0]):
                        if word[0]=='р':
                            # Keep the entire clean shaft; match only the bowl/arc.
                            if len(g.paths)!=2 or len(f.paths)<2 or m[1]!=1 or m[4]!=1:continue
                            if cKDTree(g.paths[0]).query(g.paths[1])[0].min()>12:continue
                        states.append((f.cost+g.cost+.25*m[0],[g,f],[m]))
            if not (first and word[0] in 'др' and not f.initial):
                states.append((f.cost+(1.8 if first and not f.initial else 0),[f],[]))
        states.sort(key=lambda x:x[0]);states=states[:40]
        if not states:return None
        for bank in banks[1:]:
            dest=[]
            for score,fs,ms in states:
                a=fs[-1];previous=ms[-1] if ms else None
                for b in bank:
                    # Ambiguous partial overlaps can turn н into м or leave
                    # an extra stem in ж. Require a real clean-letter core,
                    # bounded by two ordered, non-overlapping source matches.
                    ch=a.key[-1]
                    if (a.key,b.key) in PROTECTED_INTERFACES:
                        for clean in self.forms(ch)[:4]:
                            for left in self.matches(a,clean,ch):
                                if previous and (left[1]<previous[4] or (left[1]==previous[4] and left[2]<previous[6]+65)):continue
                                for right in self.matches(clean,b,ch):
                                    if right[1]<left[4] or (right[1]==left[4] and right[2]<left[6]+65):continue
                                    dest.append((score+b.cost+clean.cost+left[0]+right[0],fs+[clean,b],ms+[left,right]))
                        continue
                    for m in self.matches(a,b,a.key[-1]):
                        # Keep the actual pair transition between overlaps: no overlap windows may touch.
                        if previous and (m[1]<previous[4] or (m[1]==previous[4] and m[2]<previous[6]+65)):continue
                        dest.append((score+b.cost+m[0],fs+[b],ms+[m]))
            if not dest:return None
            dest.sort(key=lambda x:x[0]);states=[];seen=set()
            for x in dest:
                m=x[2][-1];tag=(x[1][-1].ident,m[4],round(m[6]/100))
                if tag in seen:continue
                seen.add(tag);states.append(x)
                if len(states)>=28:break
        # A terminal ц/щ must retain an actual complete descender; trimming
        # a pair's low continuation is not evidence that the final letter is
        # complete. Anchor its right-hand part in a recorded clean letter.
        if last and word[-1] in 'цщ':
            anchored=[]
            for score,fs,ms in states:
                for clean in self.forms(word[-1],False,True)[:6]:
                    # Preserve the WHOLE identifying tail, not merely a low
                    # point somewhere in the word (р can be much lower).
                    events=[(j,float(s[np.flatnonzero(p[:,1]<-20)[0]]))
                            for j,(p,s) in enumerate(clean.arcs) if np.any(p[:,1]<-20)]
                    if not events:continue
                    tail_start=min(events)
                    for m in self.matches(fs[-1],clean,word[-1]):
                        if (m[4],m[6])>=tail_start:continue
                        prev=ms[-1] if ms else None
                        if prev and (m[1]<prev[4] or (m[1]==prev[4] and m[2]<prev[6]+65)):continue
                        anchored.append((score+clean.cost+m[0],fs+[clean],ms+[m]))
            if not anchored:return None
            states=sorted(anchored,key=lambda x:x[0])[:28]
        for score,fs,ms in states:
            result=self.assemble(fs,ms)
            if result:
                paths,diag,cores=result
                return paths,{'word':word,'pairs':[f.ident for f in fs if len(f.key)==2], 'initial_clean':len(fs[0].key)==1,'seams':diag,'cores':cores,'sources':[f.source for f in fs],'score':score}
        return None

    def word(self,word):
        # Prefer a complete overlapping chain. If impossible, retain maximal
        # supported chains, with a genuine lift at unsupported boundaries.
        full=self.chain(word)
        if full:return full
        if not self.recovery:
            if self.recovery_engine is None:self.recovery_engine=Engine(self.font,self.hw,recovery=True)
            recovered=self.recovery_engine.chain(word)
            if recovered:
                recovered[1]['recovery']=True
                return recovered
        n=len(word);dp={0:(0.,[],[])}
        for i in range(n):
            if i not in dp:continue
            score,chunks,cuts=dp[i]
            for j in range(i+1,n+1):
                k=word[i:j]
                if len(k)==1:
                    bank=self.forms(k,i==0,j==n)
                    if not bank:continue
                    f=bank[0];r=([p.tolist() for p in f.paths],{'word':k,'pairs':[],'seams':[],'sources':[f.source],'score':f.cost,'initial_clean':bool(i==0 and f.initial)})
                else:
                    r=self.chain(k,i==0,j==n)
                    if r is None:continue
                # Singletons are penalized, but not at the expense of discarding
                # a reviewed pair (especially ош/ок) across the cut.
                cut=word[i-1:i+1] if i else None
                pref=self.font.get('composition_policy',{}).get('reviewed_pair_sources',{})
                cost=score+(12+(9 if cut in pref else 0) if cut else 0)+(3 if len(k)==1 else 0)+.10*r[1]['score']
                if j not in dp or cost<dp[j][0]:dp[j]=(cost,chunks+[r],cuts+([cut] if cut else []))
        if n not in dp:return None
        _,chunks,cuts=dp[n];source_cuts=list(cuts);cuts=list(cuts)
        out=[];records=[];connections=[];last_paths=None
        for paths,rec in chunks:
            pp=[np.asarray(p,float) for p in paths];pts=np.concatenate(pp)
            if out:
                old=np.concatenate(out); gap=65.
                # Place independent chunks using body contours, not a long
                # artificial bridge. Avoid overlap at any shared writing height.
                required=[old[:,0].max()-pts[:,0].min()+gap]
                off=required[0]
                if self.integrity_enabled and records[-1]['word'].endswith('б'):
                    from .b_connections import contour_offset
                    off=contour_offset(out,pp,gap)
            else:off=-pts[:,0].min()
            placed=[p+[off,0] for p in pp]
            if self.integrity_enabled and last_paths is not None and records[-1]['word'].endswith('б'):
                from .b_connections import lower_bowl_join
                join=lower_bowl_join(self.integrity,last_paths,placed,records[-1]['word'],rec['word'],f'b-outlet:{word}:{len(records)}')
                if join:
                    curve,info=join
                    placed[0]=np.vstack((curve,placed[0][1:]));connections.append(info)
                    if info['pair'] in cuts:cuts.remove(info['pair'])
            out.extend(placed);last_paths=[p+[off,0] for p in pp];records.append(rec)
        result=([p.tolist() for p in out],{'word':word,'pairs':[p for r in records for p in r['pairs']],'seams':[s for r in records for s in r['seams']],'cuts':cuts,'source_chunk_boundaries':source_cuts,'generated_connections':connections,'chunks':records,'initial_clean':records[0].get('initial_clean',False),'score':dp[n][0]})
        if not self.recovery:
            alternate=self.recovery_engine.word(word)
            if alternate and len(alternate[1].get('cuts',[]))<len(cuts):
                alternate[1]['recovery']=True
                return alternate
        return result
