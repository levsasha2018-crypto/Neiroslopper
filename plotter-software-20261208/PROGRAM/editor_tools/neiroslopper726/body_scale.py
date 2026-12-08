"""Writing-body calibration, before pair matching; source strokes stay immutable.

An ordinary companion letter measures the writing band of a pair. The full
frame of з/у/р includes a descender and is deliberately never used as x-height.
Measurements use equal-distance samples rather than SVG's uneven point density.
"""
import copy
import numpy as np

ORDINARY = frozenset('аегиклмнопстхчшыьэюя')
DESCENDERS = frozenset('дзруфцщ')
ASCENDERS = frozenset('бвф')


def _samples(strokes):
    result=[]
    for st in strokes:
        p=np.asarray(st,float)
        if len(p)<2:continue
        arc=np.r_[0,np.cumsum(np.linalg.norm(np.diff(p,axis=0),axis=1))]
        keep=np.r_[True,np.diff(arc)>1e-8];p=p[keep];arc=arc[keep]
        if len(p)<2:continue
        t=np.linspace(0,arc[-1],max(3,min(1200,int(arc[-1]/7)+1)))
        result.append(np.column_stack([np.interp(t,arc,p[:,i]) for i in (0,1)]))
    return np.concatenate(result) if result else np.empty((0,2))


def companion_bands(key,variant):
    """Independent writing-body anchors from ordinary edge letters only."""
    p=_samples(variant['strokes'])
    if not len(p):return []
    left,right=np.min(p[:,0]),np.max(p[:,0]);width=right-left
    if width<5:return []
    anchors=[]
    if len(key)==1 and key in ORDINARY:
        ranges=[(key,0.,1.)]
    elif len(key)==2:
        ranges=[(key[0],.02,.45),(key[1],.55,.98)]
    else:return []
    for ch,a,b in ranges:
        if ch not in ORDINARY:continue
        q=p[(p[:,0]>=left+a*width)&(p[:,0]<=left+b*width)]
        if len(q)<12:continue
        low,high=np.quantile(q[:,1],[.025,.975])
        if high-low<65:continue
        anchors.append({'x':float(np.median(q[:,0])), 'low':float(low),
                        'high':float(high), 'letter':ch})
    return anchors


def normalize_form(key,prepared):
    measure=prepared.get('body_measurement')
    if measure and measure.get('apply'):
        if prepared.get('writing_body_calibration',{}).get('measurement_id')==measure['id']:
            return dict(prepared)
        out=dict(prepared);anchors=measure['anchors'];xs=np.array([a['x'] for a in anchors]);lo=np.array([a['low'] for a in anchors]);hi=np.array([a['high'] for a in anchors]);factor=500/float(np.median(hi-lo));strokes=[]
        for st in prepared['strokes']:
            p=np.asarray(st,float);bottom=np.interp(p[:,0],xs,lo);top=np.interp(p[:,0],xs,hi)
            strokes.append(np.column_stack((p[:,0]*factor,(p[:,1]-bottom)*500/(top-bottom))).tolist())
        out['strokes']=strokes;out['advance']=prepared.get('advance',max(p[0] for st in prepared['strokes'] for p in st)+70)*factor
        out['writing_body_calibration']={'measurement_id':measure['id'],'method':measure['method'],'confidence':measure['confidence'],'anchors':anchors,'output_band':[0.,500.],'applied':True,'scale_x':factor}
        return out
    if prepared.get('clean_alphabet'):
        return dict(prepared)
    out=dict(prepared)
    if not key.isalpha():return out
    trusted=bool(prepared.get('natural_fragment') or prepared.get('body_band') or
                 prepared.get('vertical_warp') or prepared.get('composition_normalization'))
    anchors=companion_bands(key,prepared)
    # Calibrated natural multi-letter fragments keep their reviewed band.
    # Complex pairs with no ordinary anchor need reviewed measurements.
    if not anchors:
        out['writing_body_calibration']={'band':[0.,500.],
            'method':'reviewed-band' if trusted else 'needs-review',
            'confidence':'high' if trusted else 'unmeasured'}
        return out
    anchors.sort(key=lambda a:a['x'])
    lows=np.array([a['low'] for a in anchors]);highs=np.array([a['high'] for a in anchors])
    heights=highs-lows;body=float(np.median(heights));low=float(np.median(lows))
    factor=500/body
    if not .40<=factor<=5.0:
        out['writing_body_calibration']={'band':[low,low+body],
            'method':'out-of-range','confidence':'unmeasured'}
        return out
    # Do not amplify minor pen overshoots or numerical sampling differences.
    # A clear small companion is corrected even in a globally calibrated pair.
    # First release is conservative: repair clearly shrunken writing bodies.
    # Subtle local envelopes are not reliable enough to warp every calibrated
    # source. Doing so can destroy an otherwise correct shared-letter match.
    needs=bool((np.any(heights<310) or np.any(lows>180)) and not trusted)
    meta={'band':[low,low+body], 'anchors':anchors,
          'method':'ordinary-companion' if len(anchors)==1 else 'local-letter-bands',
          'confidence':'high' if len(key)<=2 else 'reviewed',
          'applied':needs,'scale_x':factor if needs else 1.}
    out['writing_body_calibration']=meta
    upper=max(y for st in prepared['strokes'] for x,y in st)
    cap_upper=any(ch in 'бв' for ch in key) and upper>1400
    if not needs and not cap_upper:return out
    centers=np.array([a['x'] for a in anchors])
    # Stable vertical mapping: independent nearby body bands, continuous at
    # joins. Horizontal scaling is uniform and preserves the pair's proportions.
    strokes=[]
    for st in prepared['strokes']:
        p=np.asarray(st,float)
        if needs:
            bot=np.interp(p[:,0],centers,lows)
            top=np.interp(p[:,0],centers,highs);yy=(p[:,1]-bot)*500/(top-bot)
            strokes.append(np.column_stack((p[:,0]*factor,yy)).tolist())
        else:strokes.append(p.tolist())
    # Real tails remain real tails. Keep them out of the writing body and avoid
    # magnifying an entire source descender threefold when enlarging its bowl.
    allp=np.concatenate(strokes);depth=max(0.,-float(allp[:,1].min()))
    ceiling=max(500.,float(allp[:,1].max()))
    tail_limit=850. if any(c in 'дзруф' for c in key) else 330.
    upper_limit=1250.
    for st in strokes:
        for p in st:
            if p[1]<0 and depth>tail_limit:p[1]*=tail_limit/depth
            if p[1]>500 and ceiling>upper_limit:p[1]=500+(p[1]-500)*(upper_limit-500)/(ceiling-500)
    out['strokes']=strokes
    out['advance']=prepared.get('advance',max(p[0] for st in prepared['strokes'] for p in st)+70)*(factor if needs else 1.)
    out['writing_body_calibration']['output_band']=[0.,500.]
    return out
