"""Reject destructive source overlaps: a match must retain real letter ink.

Body loops and descenders are witnessed by actual source polylines, not by
word-level bounding boxes. No replacement letters or synthetic joins here.
"""
import numpy as np
from scipy.spatial import cKDTree

LOOP_LETTERS=frozenset('абвдеоёрфыьъюя')
TAIL_LETTERS=frozenset('дзруфцщ')

class Integrity:
    def __init__(self):self.cache={};self.last_failure=None
    def witnesses(self,f,side,ch):
        tag=(f.ident,side,ch)
        if tag in self.cache:return self.cache[tag]
        mid=(f.bounds[0]+f.bounds[1])/2
        def belongs(x):return len(f.key)==1 or (x>=mid if side=='tail' else x<=mid)
        loops=[];tails=[]
        for stroke,(p,s) in enumerate(f.arcs):
            if ch in LOOP_LETTERS and s[-1]>350:
                t=np.linspace(0,s[-1],min(1000,max(25,int(s[-1]/12)+1)))
                q=np.column_stack([np.interp(t,s,p[:,j]) for j in (0,1)])
                for a,b in cKDTree(q).query_pairs(18):
                    if b<a:a,b=b,a
                    if t[b]-t[a]<300:continue
                    part=q[a:b+1];center=part.mean(axis=0)
                    if not belongs(center[0]) or not -30<=center[1]<=550:continue
                    if np.ptp(part[:,0])<80 or np.ptp(part[:,1])<90:continue
                    area=abs(float(np.sum(part[:,0]*np.roll(part[:,1],-1)-part[:,1]*np.roll(part[:,0],-1))/2))
                    if area<6500:continue
                    loops.append((area,part))
            if ch in TAIL_LETTERS:
                indices=np.flatnonzero(p[:,1]<-45)
                if len(indices):
                    runs=np.split(indices,np.flatnonzero(np.diff(indices)>1)+1)
                    for run in runs:
                        if len(run)<3:continue
                        part=p[max(0,run[0]-1):min(len(p),run[-1]+2)]
                        if part[:,1].min()>-80 or not belongs(float(part[np.argmin(part[:,1]),0])):continue
                        if np.linalg.norm(np.diff(part,axis=0),axis=1).sum()<130:continue
                        tails.append(part)
        # A letter's main body loop is more informative than microscopic curls.
        # In б/в the lower bowl is the writing body. An uncalibrated upper
        # loop can be larger; choosing it by area swaps two different parts.
        chosen=(min(loops,key=lambda x:float(x[1][:,1].mean())) if ch in 'бв' else max(loops,key=lambda x:x[0])) if loops else None
        answer={'loop':chosen[1] if chosen else None,
                'tail':min(tails,key=lambda p:p[:,1].min()) if tails else None}
        self.cache[tag]=answer;return answer
    def window_compatible(self,a,b,ch,p,q):
        if ch not in 'бв':return True
        left=self.witnesses(a,'tail',ch)['loop'];right=self.witnesses(b,'head',ch)['loop']
        if left is None or right is None:return True
        on_left=float(np.mean(cKDTree(left).query(p)[0]<40))
        on_right=float(np.mean(cKDTree(right).query(q)[0]<40))
        # A window straddling a bowl boundary is ambiguous, not a mismatch.
        # Only reject clear lower-bowl versus other-part substitutions here;
        # the complete assembled body is still checked by validate().
        return not ((on_left>.60 and on_right<.10) or (on_right>.60 and on_left<.10))
    @staticmethod
    def preserved(tree,points,offset,tolerance=42):
        if points is None:return False
        if len(points)>90:points=points[np.linspace(0,len(points)-1,90).astype(int)]
        dist=tree.query(points+[offset,0])[0]
        return bool(np.quantile(dist,.90)<=tolerance and dist.max()<=tolerance*2)
    def validate(self,forms,seams,paths):
        offsets=[0.]
        for seam in seams:offsets.append(offsets[-1]+seam[7])
        tree=cKDTree(np.concatenate(paths))
        for i,(a,b) in enumerate(zip(forms,forms[1:])):
            ch=a.key[-1];wa=self.witnesses(a,'tail',ch);wb=self.witnesses(b,'head',ch)
            for kind in ('loop','tail'):
                candidates=[(wa[kind],offsets[i]),(wb[kind],offsets[i+1])]
                if not any(p is not None for p,x in candidates):continue
                if not any(self.preserved(tree,p,x) for p,x in candidates):
                    self.last_failure={'letter':ch,'kind':kind,'left':a.ident,'right':b.ident}
                    return False
        self.last_failure=None;return True
