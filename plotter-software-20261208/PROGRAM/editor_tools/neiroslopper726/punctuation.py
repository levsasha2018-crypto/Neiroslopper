"""Geometric writing strokes for the author's selected punctuation sizes.

Y is upward in glyphs, downward in mixed_paths(), like the public renderer.
Dot diameters are drawn geometrically with a fixed-width pen, not by changing
SVG stroke width. No source letter geometry is modified.
"""
import math
import re

SUPPORTED=frozenset('.,:—«»„“”"')
WIDTH=13.


def dot(x,y,diameter):
    radius=max(0.,(diameter-WIDTH)/2);turns=max(.1,radius/7.)
    count=max(15,math.ceil(turns*72))
    return [[x+radius*t*math.cos(t*turns*2*math.pi),
             y+radius*t*math.sin(t*turns*2*math.pi)]
            for t in (i/(count-1) for i in range(count))]


def cubic(a,b,c,d):
    return [[(1-t)**3*a[j]+3*(1-t)**2*t*b[j]+3*(1-t)*t*t*c[j]+t**3*d[j]
             for j in (0,1)] for t in (i/31 for i in range(32))]


def comma(x,y,s):
    return [dot(x,y+20*s,max(WIDTH,30*s)),
            cubic((x+2*s,y+18*s),(x+18*s,y-9*s),
                  (x-4*s,y-48*s),(x-30*s,y-72*s))]


def glyph(ch,font,scale_override=None):
    profile=font.get('punctuation_profile',{})
    if ch not in SUPPORTED or ch=='"':raise ValueError('Unsupported punctuation: '+ch)
    kind={'.':'dot',',':'comma',':':'colon','—':'dash','«':'guillemets','»':'guillemets',
          '„':'curly_quotes','“':'curly_quotes','”':'curly_quotes'}[ch]
    s=float(scale_override if scale_override is not None else profile.get('scales',{}).get(kind,1.))
    if not .1<=s<=5:raise ValueError('Punctuation scale out of range')
    if ch=='.':paths=[dot(0,15*s,max(WIDTH,30*s))]
    elif ch==',':paths=comma(0,0,s)
    elif ch==':':paths=[dot(0,15*s,max(WIDTH,30*s)),dot(0,225*s,max(WIDTH,30*s))]
    elif ch=='—':paths=[[[0,250],[190*s,250+4*s],[380*s,250]]]
    elif ch in '«»':
        sign=1 if ch=='«' else -1
        paths=[[[sign*(x+i*85*s),y] for x,y in [[70*s,250+90*s],[0,250],[70*s,250-90*s]]]
               for i in [0,1]]
    else:paths=sum([comma(i*65*s,0 if ch=='„' else 500-30*s,s) for i in [0,1]],[])
    left=min(x for p in paths for x,y in p);right=max(x for p in paths for x,y in p)
    paths=[[[x-left,y] for x,y in p] for p in paths]
    return {'strokes':paths,'width':right-left,'scale':s,'kind':kind}


def mixed_paths(text,font,word_paths):
    """Place selected punctuation beside unchanged word-renderer output."""
    profile=font['punctuation_profile'];result=[];x=0.;y=0.;previous=None;quote_open=False
    tokens=re.findall(r'\s+|[а-яёА-ЯЁ]+|.',text)
    for token in tokens:
        if token.isspace():
            for ch in token:
                if ch=='\n':x=0.;y+=1700.;previous=None
                elif ch=='\t':x+=4*profile.get('word_space',470.);previous=None
                else:x+=profile.get('word_space',470.);previous=None
            continue
        if token in SUPPORTED:
            ch=token
            if ch=='"':
                style=profile.get('straight_quote_style','guillemets')
                ch=('«' if not quote_open else '»') if style=='guillemets' else ('„' if not quote_open else '“')
                quote_open=not quote_open
            if previous is not None:x+=profile.get('sign_gap',65.)
            g=glyph(ch,font)
            result.extend([[(px+x,y-py) for px,py in p] for p in g['strokes']])
            x+=g['width'];previous='punctuation'
        else:
            paths=word_paths(token)
            if not paths:continue
            if previous is not None:x+=profile.get('sign_gap',65.)
            left=min(px for p in paths for px,py in p);right=max(px for p in paths for px,py in p)
            result.extend([[(px-left+x,py+y) for px,py in p] for p in paths])
            x+=right-left;previous='word'
    return result
