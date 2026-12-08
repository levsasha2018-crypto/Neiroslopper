"""Author-directed б outlet: leave the lower bowl and rise to the next entry.

Recorded strokes are kept intact. Generated curves and placements are logged,
so these joins cannot be mistaken for an original recorded pair.
"""
from types import SimpleNamespace
import numpy as np


def arcs(paths):
    result=[]
    for path in paths:
        p=np.asarray(path,float)
        s=np.r_[0.,np.cumsum(np.linalg.norm(np.diff(p,axis=0),axis=1))]
        keep=np.r_[True,np.diff(s)>1e-8]
        result.append((p[keep],s[keep]))
    return result


def dense(paths):
    result=[]
    for p,s in arcs(paths):
        t=np.linspace(0,s[-1],max(2,int(s[-1]/12)+1))
        result.append(np.column_stack([np.interp(t,s,p[:,j]) for j in (0,1)]))
    return np.concatenate(result)


def contour_offset(left,right,gap=65.):
    """Clearance at common writing heights, including tails and upper flourishes."""
    a=dense(left);b=dense(right);required=[]
    for y in np.arange(min(a[:,1].min(),b[:,1].min()),max(a[:,1].max(),b[:,1].max())+40,40):
        aa=a[np.abs(a[:,1]-y)<40];bb=b[np.abs(b[:,1]-y)<40]
        if len(aa) and len(bb):required.append(aa[:,0].max()-bb[:,0].min()+gap)
    return max(required) if required else a[:,0].max()-b[:,0].min()+gap


def lower_bowl_join(guard,left,right,left_word,right_word,ident):
    if not left_word.endswith('б') or not right_word:return None
    pts=np.concatenate(left)
    form=SimpleNamespace(key=left_word[-2:],ident=ident,arcs=arcs(left),
                         bounds=(pts[:,0].min(),pts[:,0].max()))
    loop=guard.witnesses(form,'tail','б')['loop']
    if loop is None:return None
    bottom=float(loop[:,1].min());height=float(np.ptp(loop[:,1]))
    lower=loop[loop[:,1]<=bottom+.18*height]
    a=lower[np.argmax(lower[:,0])].copy()
    b=np.asarray(right[0][0],float).copy()
    dx,dy=b-a
    if not 20<=dx<=850 or not -25<=dy<=850:return None
    c=a+[min(dx*.45,150.),min(max(dy*.15,0.),75.)]
    d=b-[min(dx*.22,120.),min(max(dy*.20,0.),100.)]
    t=np.linspace(0,1,48)[:,None]
    curve=(1-t)**3*a+3*(1-t)**2*t*c+3*(1-t)*t*t*d+t**3*b
    return curve,{'pair':'б'+right_word[0],'method':'author_lower_bowl_rising_curve',
                  'start':a.tolist(),'end':b.tolist(),'controls':[c.tolist(),d.tolist()],
                  'bowl_bottom':bottom,'bowl_height':height,'source_ink_unchanged':True}
