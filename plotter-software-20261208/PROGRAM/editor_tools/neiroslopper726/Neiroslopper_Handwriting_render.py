"""Render Neiroslopper stroke data with NumPy and SciPy."""
import random,re,math,xml.etree.ElementTree as ET
import sys
PAIR_FIRST=True

def _main_stroke(variant):
    return max(range(len(variant["strokes"])),key=lambda i:sum(math.dist(a,b) for a,b in zip(variant["strokes"][i],variant["strokes"][i][1:])))

def _ink_bounds(variant):
    xs=[p[0] for st in variant["strokes"] for p in st]
    return min(xs),max(xs)

def _spacing_bounds(variant):
    if variant.get('separate_upper_branch'):
        xs=[p[0] for st in variant['strokes'] for p in st if -50<=p[1]<=550]
        return min(xs),max(xs)
    return _ink_bounds(variant)

def _transition(font,previous_key,current_key):
    if previous_key is None:return {}
    # These are reusable letter-boundary adjustments learned from reviewed words.
    profile=font.get("connection_profiles",{}).get(previous_key[-1]+current_key[0],{})
    if profile.get("from_tokens") and previous_key not in profile["from_tokens"]:return {}
    return profile

def _legacy_layout(text,font,use_ligatures=True,seed=None,rng=None,uses=None):
    rng=random.Random(seed) if rng is None else rng
    uses={} if uses is None else uses
    x=y=0;placed=[];i=0;previous=None
    while i<len(text):
        ch=text[i]
        if ch=="\n":x=0;y+=1700;i+=1;previous=None;continue
        if ch==" ":x+=400;i+=1;previous=None;continue
        if ch=="\t":x+=1600;i+=1;previous=None;continue
        pair=text[i:i+2]
        key=pair if use_ligatures and len(pair)==2 and pair in font.get("ligatures",{}) else ch
        word_tail=text[i:].split()[0]
        if use_ligatures and len(word_tail)==3 and word_tail[-2:] in font.get("preferred_terminal_ligatures",[]):key=ch
        choices=font.get("ligatures",{}).get(key) if len(key)==2 else (font.get("clean_glyphs",{}).get(key) if not use_ligatures else None) or font["glyphs"].get(key)
        if not choices:raise ValueError(f"No glyph for {ch!r} at position {i}; uppercase, digits and punctuation are not included.")
        v=rng.choice(choices) if seed is not None else choices[uses.get(key,0)%len(choices)]
        uses[key]=uses.get(key,0)+1
        entry_profile=_transition(font,previous[3] if previous is not None else None,key)
        if entry_profile.get("prefer_left_entry"):
            candidates=[candidate for candidate in choices if candidate["strokes"][_main_stroke(candidate)][0][0]-_ink_bounds(candidate)[0]<=80]
            if candidates:v=min(candidates,key=lambda candidate:abs(candidate["advance"]-v["advance"]))
        main=v["strokes"][_main_stroke(v)];ink_left,ink_right=_ink_bounds(v)
        if previous is not None:
            end_x,end_y,previous_right,previous_key=previous
            profile=_transition(font,previous_key,key)
            gap=85
            if profile.get("rising_join"):
                gap=max(gap,min(360,abs(main[0][1]-end_y)*.6))
            proposed=end_x+gap-main[0][0]
            if proposed>x-300 or profile:x=proposed
            if profile.get("clear_ink"):
                x=max(x,previous_right+profile.get("ink_gap",45)-ink_left)
        placed.append((key,v,x,y))
        exit_stroke=v["strokes"][v.get("exit_stroke",_main_stroke(v))]
        previous=(exit_stroke[-1][0]+x,exit_stroke[-1][1],ink_right+x,key)
        x+=v["advance"];i+=len(key)
    return placed

def _fragment_choices(key,font):
    return font.get('contextual_fragments',{}).get(key)

def _quantile(values,fraction):
    values=sorted(values)
    return values[min(len(values)-1,round((len(values)-1)*fraction))]

def _context_variant(key,variant):
    result=dict(variant)
    if variant.get('natural_fragment'):return result
    points=[p for st in variant['strokes'] for p in st]
    band=variant.get('body_band')
    if band:bottom,top=band
    elif all(ch in 'аегиклмнопстхчшыьэюя' for ch in key):
        bottom=min(y for x,y in points);top=max(y for x,y in points)
    elif key in ['р','у']:
        # Their old writing line is known. A full bbox would include the tail.
        bottom=0;top=max(y for x,y in points)
    else:
        # Unreviewed complex forms cannot be calibrated from their full frame.
        # Keep their source metrics rather than magnifying a narrow r/u stem.
        return result
    if top-bottom<1:return result
    scale=500/(top-bottom)
    result['strokes']=[[(x*scale,(y-bottom)*scale) for x,y in st] for st in variant['strokes']]
    if variant.get('composition_descender_limit'):
        depth=-min(y for st in result['strokes'] for x,y in st)
        shrink=min(1.,variant['composition_descender_limit']/max(1.,depth))
        result['strokes']=[[(x,y if y>=0 else y*shrink) for x,y in st] for st in result['strokes']]
    result['advance']=variant['advance']*scale
    result['composition_normalization']={'scale':scale,'baseline':bottom}
    return result

def _coarse(paths,limit=28):
    return [st if len(st)<=limit else [st[round(i*(len(st)-1)/(limit-1))] for i in range(limit)] for st in paths]

def _curve_between(a,b,outgoing,incoming,h1,h2):
    c1=(a[0]+outgoing[0]*h1,a[1]+outgoing[1]*h1)
    c2=(b[0]-incoming[0]*h2,b[1]-incoming[1]*h2)
    return [tuple((1-t)**3*a[q]+3*(1-t)**2*t*c1[q]+3*(1-t)*t*t*c2[q]+t**3*b[q] for q in (0,1)) for t in [i/16 for i in range(17)]]

def _find_connection(previous,current,ink):
    a,b=previous[-1],current[0];dx=b[0]-a[0];distance=math.dist(a,b)
    if not (-45<=dx<=600 and distance<=780):return None
    if distance<1:return [a,b]
    outgoing=_end_direction(previous);incoming=_end_direction(current,True)
    base=min(140,max(25,distance*.36))
    choices=[]
    for h1,h2 in [(base,base),(base*1.45,base*.7),(base*.7,base*1.45),(60,60),(130,80),(180,130)]:
        curve=_curve_between(a,b,outgoing,incoming,h1,h2)
        if not _bridge_crosses_ink(curve,ink,tolerance=25):
            length=sum(math.dist(p,q) for p,q in zip(curve,curve[1:]))
            choices.append((length,curve))
    return min(choices,key=lambda item:item[0])[1] if choices else None

def _prepare_form_v70(key,variant):
    if variant.get("clean_alphabet"):
        return dict(variant, composition_active=True, compatibility_plan=True)
    v=_context_variant(key,variant)
    # Explicit writing-band calibration for every ordinary contextual fragment,
    # too: board zoom must not survive into the output size.
    if variant.get('natural_fragment') and all(ch in 'аегиклмнопстхчшыьэюя' for ch in key):
        points=[p for st in v['strokes'] for p in st];low=min(y for x,y in points);high=max(y for x,y in points)
        if high-low>1:
            factor=500/(high-low)
            v['strokes']=[[(x*factor,(y-low)*factor) for x,y in st] for st in v['strokes']]
            v['advance']*=factor
    v['entry_stroke']=v.get('entry_stroke',_main_stroke(v))
    v['exit_stroke']=v.get('contextual_exit_stroke',v.get('exit_stroke',_main_stroke(v)))
    if v.get('body_branch_split_index') is not None:
        split=v['body_branch_split_index'];body=v['strokes'][0]
        v['strokes']=[body[:split+1],body[split:]]+list(v['strokes'][1:])
        v['entry_stroke']=v['exit_stroke']=v['contextual_exit_stroke']=0
        v['separate_upper_branch']=True
    # These audited compounds contain two letter bodies, not a dot or r shaft.
    if key in ['ье','ья','ьн'] and len(v['strokes'])==2 and not v.get('author_internal_route'):
        v['entry_stroke']=0;v['exit_stroke']=1
        curve=_find_connection(v['strokes'][0],v['strokes'][1],v['strokes'])
        if curve:
            v['strokes']=[list(v['strokes'][0])+curve[1:]+list(v['strokes'][1][1:])]
            v['entry_stroke']=v['exit_stroke']=0
            v['contextual_exit_stroke']=0
            v['internal_body_join']=True
    v['composition_active']=True;v['compatibility_plan']=True
    return v

BODY_SCALE_ENABLED=True

def _prepare_form(key,variant):
    prepared=_prepare_form_v70(key,variant)
    if not BODY_SCALE_ENABLED:return prepared
    from .body_scale import normalize_form
    return normalize_form(key,prepared)

def _boundary_form(key,variant,first,last):
    if variant.get("clean_alphabet"):return dict(variant)
    v=dict(variant);strokes=list(v['strokes']);changed=False
    manual_start=first and v.get('author_word_start_trim') is not None
    if manual_start:
        i=v['entry_stroke'];cut=v['author_word_start_trim']
        if 0<cut<len(strokes[i])-2:
            strokes[i]=strokes[i][cut:];changed=True;v['initial_connector_trimmed']=cut
            if v.get('author_initial_hook'):
                # Author-drawn upper lip of initial с; retain its complete
                # original body after the hook. Do not reintroduce the lead-in.
                x,y=strokes[i][0];cfg=v['author_initial_hook'];w=cfg['width'];rise=cfg['rise'];drop=cfg['drop']
                a=(x+w,y-drop);b=(x+w*.68,y+rise);c=(x+w*.28,y+rise);end=(x,y)
                hook=[tuple((1-t)**3*a[q]+3*(1-t)**2*t*b[q]+3*(1-t)*t*t*c[q]+t**3*end[q] for q in (0,1)) for t in [j/24 for j in range(25)]]
                strokes[i]=hook+list(strokes[i][1:]);v['author_hook_points']=len(hook)
    if first and not manual_start and not v.get('derived_pair_keys') and v.get("source_file") not in _NEW_SAMPLE_SOURCES and key not in ("мо","со","во","ин"):
        i=v['entry_stroke'];st=strokes[i];cut=v.get('word_start_trim',0)
        if key=='с':cut=max(cut,next(j for j,p in enumerate(st) if p[1]==max(q[1] for q in st)))
        if v.get("source_file") in _NEW_SAMPLE_SOURCES and v.get("natural_fragment"):cut=0
        elif not cut and key[0] in 'кнптчшщыьр' and len(st)>8:
            # A diagonal approach before a complete near-vertical downstroke
            # is a connector. Never use this rule for м/л or closed bowls.
            travel=0
            for peak in range(2,len(st)-3):
                travel+=math.dist(st[peak-1],st[peak])
                if travel>650:break
                if st[peak][1]<350 or st[peak+1][1]>st[peak][1]:continue
                if st[peak][0]-min(p[0] for p in st[:peak])<80:continue
                xs=[]
                for j in range(peak,min(len(st),peak+100)):
                    xs.append(st[j][0])
                    if max(xs)-min(xs)>70:break
                    if st[peak][1]-st[j][1]>=180:
                        cut=peak;break
                if cut:break
        if cut and cut<len(st)-2:
            strokes[i]=st[cut:];changed=True;v['initial_connector_trimmed']=cut
    if last:
        i=v['exit_stroke'];st=strokes[i];cut=v.get('word_end_trim')
        if cut is not None and 1<cut<len(st)-2:
            strokes[i]=st[:cut+1];changed=True;v['terminal_connector_trimmed']=len(st)-cut-1
        elif len(st)>8 and st[-1][1]<350:
            # Only a final low monotonic extension outside the completed body.
            j=len(st)-1
            while j>1 and st[j][0]>=st[j-1][0]-2 and st[j][1]>=st[j-1][1]-3:j-=1
            if j>3:
                body_right=max(p[0] for p in st[:j+1])+20
                keep=next((k for k in range(j+1,len(st)) if st[k][0]>body_right),None)
                if keep is not None and 1<keep<len(st)-2:
                    strokes[i]=st[:keep+1];changed=True;v['terminal_connector_trimmed']=len(st)-keep-1
    if changed:
        v['strokes']=strokes;v['advance']=max(x for st in strokes for x,y in st)+70
        v['_form_id']=v.get('_form_id',key)+f':boundary{int(first)}{int(last)}'
    return v

def _form_cost(key,v):
    # Detached dots/accents and r/b stems are legitimate source pen lifts.
    marks=key.count('р')+key.count('б')+2*key.count('ё')+key.count('й')
    if v.get("source_file") in _NEW_SAMPLE_SOURCES and (key.startswith("к") or key in ("ок","ьш","ом")):marks+=1
    extra=max(0,len(v['strokes'])-1-marks)
    start=v['strokes'][v['entry_stroke']][0]
    end=v['strokes'][v['exit_stroke']][-1]
    left,right=_spacing_bounds(v)
    cost=extra*2.7+.13+v.get('author_style_penalty',0.)
    cost+=max(0,start[0]-left-100)/700+max(0,right-end[0]-120)/700
    if v.get('natural_fragment'):cost-=.09*len(key)
    if v.get('source_file') in _NEW_SAMPLE_SOURCES:cost-=.30
    if v.get('internal_body_join'):cost+=.05
    # Prefer visually selected source variants, not word-specific substitutions.
    if key=='ок' and v.get('source_file')=='board-export-1796586363922.svg' and v.get('source_path_indices')==[71,72]:cost-=1.4
    if key=='нн' and v.get('source_path_indices')==[438]:cost-=1.4
    if key=='иш' and len(v['strokes'])==1:cost-=.9
    return cost

_COMPOSITION_CACHES=[]

def clear_layout_cache():
    _COMPOSITION_CACHES.clear()

def _composition_cache(font):
    for saved in _COMPOSITION_CACHES:
        if saved['font'] is font:return saved
    result={'font':font,'forms':{},'links':{},'words':{},'alternatives':{},'refined':set()}
    _COMPOSITION_CACHES.append(result)
    if len(_COMPOSITION_CACHES)>2:del _COMPOSITION_CACHES[0]
    return result

# Experimental word-start bank, visually reviewed against the v5.5 source strokes.
# Identifiers are original SVG path indices, not word-specific exceptions.
_WORD_START_SINGLE = {'а': [(48,), (49,), (50,), (51,), (52,), (53,), (54,), (58,)], 'б': [(69,)], 'в': [(77,), (78,), (79, 80), (81, 82), (84,), (86,), (87,), (89,)], 'г': [(91,), (94,), (96,), (97,)], 'д': [(98,), (100,), (101,), (102,), (103,), (104,), (105,), (106,), (107,), (108,)], 'е': [(109,), (114,), (115,), (120,)], 'ё': [(165, 166, 167)], 'ж': [(122,), (123,), (124,), (125,), (127,), (128,), (129,)], 'з': [(130,), (131,), (132,), (133,), (134,), (135,), (136,), (137,), (138,), (139,), (140,), (141,)], 'и': [(142,), (143,), (144,), (145,), (146,)], 'й': [(152, 153), (154, 155), (156, 157), (158, 159)], 'к': [(169, 170), (171, 172), (173, 174), (175, 176), (177, 178), (179, 180), (181, 182), (183, 184), (185, 186), (187, 188), (189, 190), (191, 192)], 'л': [(195,), (196,), (197,), (198,), (199,), (200,), (201,), (202,)], 'м': [(203,), (204,), (205,), (206,), (207,), (208,), (209,), (210,), (211,), (212,), (213,), (214,)], 'н': [(215,), (216,), (217,), (218,), (220, 221), (222,), (223,), (224,), (225,)], 'о': [(226,), (227,), (228,), (229,), (230, 231), (232, 233), (235,), (236,), (237,), (238,), (239, 240), (241, 242)], 'п': [(243,), (246,), (247,), (248,), (250,), (251,), (252,), (253,), (254,), (255,), (244,)], 'р': [(256, 257), (258, 259), (260, 261), (262, 263)], 'с': [(280,), (281,), (282,), (288,), (289,), (290,), (291,), (284,)], 'т': [(296,), (297,), (299,), (300,), (301,), (302,), (303,)], 'у': [(304,), (305,), (306,), (307,), (308,), (309,), (310,), (311,)], 'ф': [(319, 320), (321, 322), (323, 324), (325, 326), (329,), (330, 331), (332, 333), (334, 335), (336, 337), (338, 339)], 'х': [(340, 341), (342, 343), (344, 345), (350, 351), (352, 353), (354, 355), (356, 357), (358, 359), (360, 361), (362, 363)], 'ц': [(364,), (365,), (372,), (373,), (374,), (375,), (376,), (377,)], 'ч': [(378,), (379,), (380,), (381,), (382,), (384,), (385,), (386,), (387,), (388,)], 'ш': [(389,), (390,), (391,), (394,), (395,), (396,), (397,), (398,)], 'щ': [(399,), (400,), (401,), (402,), (403,), (404,), (405,), (406,)], 'ъ': [(441, 442), (443, 444), (446,), (448, 449), (450,), (451,), (452,)], 'ы': [(432,), (433,), (435,), (438,), (439,), (440,)], 'ь': [(415,), (416, 417), (418, 419), (420, 421), (422, 423), (428,)], 'э': [(453, 454, 455), (456, 457, 458), (459, 460, 461), (462, 463, 464), (465, 466, 467), (471, 472, 473), (484, 485), (486, 487)], 'ю': [(494, 495), (496, 497), (500,), (501,), (502,), (503, 504), (505, 506), (511,), (512,)], 'я': [(513,), (514,), (516,), (517,), (518,), (519,), (520,), (521,), (522,), (523,), (524,), (526,), (527,)]}
_WORD_START_CONTEXT = frozenset('contextual:%03d'%n for n in [0, 1, 28, 29, 30, 54, 55, 79, 80, 81, 2, 32, 70, 3, 71, 72, 73, 4, 6, 8, 15, 17, 18, 24, 27, 33, 35, 38, 39, 40, 41, 46, 47, 51, 52, 82, 53, 57, 58, 59, 60, 61, 62, 65, 76, 78, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 104, 105, 106, 107, 108])

_NEW_SAMPLE_SOURCE = "board-export-1796585824731.svg"
_NEW_SAMPLE_SOURCES = {_NEW_SAMPLE_SOURCE, "board-export-1796586363922.svg", "board-export-1796587078568.svg"}

def _word_start_allowed(key, v):
    if v.get("clean_alphabet"):return True
    if v.get('derived_pair_keys'):return v.get('initial_allowed',False)
    if v.get("source_file") in _NEW_SAMPLE_SOURCES and v.get("natural_fragment"):return True
    if v.get('natural_fragment'):
        return v.get('source_sample_id') in _WORD_START_CONTEXT
    if key=='ощ' and v.get('source_file')=='board-export-1794596366203.svg' and v.get('source_path_indices')==[561]:return True
    return len(key)==1 and tuple(v.get('source_path_indices',())) in _WORD_START_SINGLE.get(key,())

def _plan_word(word,font):
    if PAIR_FIRST:
        from . import pair_first
        cache=_composition_cache(font)
        plans=cache.setdefault('pair_words',{})
        if word not in plans:plans[word]=pair_first.plan(word,font,sys.modules[__name__],cache)
        return plans[word]
    if word in font.get('composition_policy',{}).get('preserved_words',[]):return None
    cache=_composition_cache(font)
    if word in cache['words']:return cache['words'][word]
    banks=cache['forms']
    for i in range(len(word)):
        for size in range(1,min(5,len(word)-i)+1):
            key=word[i:i+size]
            if key in banks:continue
            raw=list(font.get('contextual_fragments',{}).get(key,[]))
            raw+=list(font['glyphs'].get(key,[]) if size==1 else font.get('ligatures',{}).get(key,[]) if size==2 else [])
            raw=[v for v in raw if not v.get('layout_excluded')]
            if len(key)==2 and any(ch in 'бвдзруфцщ' for ch in key):
                # Uncalibrated complex pairs are assembled from calibrated
                # components instead of inheriting a zoom-dependent full bbox.
                raw=[v for v in raw if v.get('natural_fragment') or v.get('body_band') or v.get('vertical_warp')]
            reviewed_sources=font.get('composition_policy',{}).get('reviewed_pair_sources',{}).get(key)
            if reviewed_sources:
                reviewed=[v for v in raw if v.get('source_file') in reviewed_sources]
                if reviewed:raw=reviewed
            derived=[]
            targets=font['composition_policy'].get('direct_pair_priority_v64',[])
            if size==3 and key[:2] in targets and key[1:] in targets:
                from . import overlap_join
                from types import SimpleNamespace
                derived=overlap_join.derive_triples(key,font,SimpleNamespace(_prepare_form=_prepare_form,_bridge_crosses_ink=_bridge_crosses_ink),_overlap_engine(font).metric,lambda k,v:_word_start_allowed(k,v) or k in ('мо','со','во','ин'))
            if not raw and not derived:continue
            forms=[_prepare_form(key,v) for v in raw]+derived
            for n,form in enumerate(forms):form['_form_id']=f'{key}:{n}'
            # Keep height-diverse forms as well as the best intrinsic shapes.
            ordered=sorted(forms,key=lambda v:_form_cost(key,v))
            banks[key]=ordered[:18]
            # Keep reviewed initial forms even if the internal-form beam would discard them.
            banks[('start',key)]=[v for v in ordered if _word_start_allowed(key,v) or (key in ('мо','со','во','ин') and len(v['strokes'])==1 and not v.get('natural_fragment'))][:18]
    beams={0:[(0,[])]};links=cache['links']
    for i in range(len(word)):
        for score,placed in beams.get(i,[])[:5]:
            for size in range(1,min(5,len(word)-i)+1):
                key=word[i:i+size]
                if i==0 and word.startswith('с') and size>1 and key not in font['composition_policy'].get('direct_pair_priority_v64',[]) and not any(v.get('derived_pair_keys') for v in banks.get(('start',key),[])):continue
                for candidate in banks.get(('start',key) if i==0 else key,[]):
                    v=_boundary_form(key,candidate,i==0,i+size==len(word))
                    x=0;penalty=_form_cost(key,v)
                    # Preserve a writer-reviewed joint rather than cutting
                    # between а and ч just to use a different preceding pair.
                    if i+size<len(word):
                        boundary=word[i+size-1:i+size+1]
                        penalty+=font.get('composition_policy',{}).get('pair_preferences',{}).get(boundary,0)
                    # A longer fragment can hide a reviewed pair with an older
                    # internal joint. Count that as a missed reviewed pair too.
                    reviewed_pairs=font.get('composition_policy',{}).get('reviewed_pair_sources',{})
                    if size>2:
                        penalty+=sum(font['composition_policy']['pair_preferences'].get(key[j:j+2],0) for j in range(size-1) if (key[j:j+2] in reviewed_pairs or key[j:j+2] in font['composition_policy'].get('direct_pair_priority_v64',[])) and key[j:j+2] not in v.get('derived_pair_keys',[]))
                    if placed:
                        previous=placed[-1];pv=previous[1]
                        cache_key=(pv['_form_id'],v['_form_id'])
                        if cache_key not in links:
                            end=pv['strokes'][pv['exit_stroke']][-1]
                            start=v['strokes'][v['entry_stroke']][0]
                            delta=abs(end[1]-start[1]);left,right=_spacing_bounds(v)
                            offset=max(end[0]+55+min(160,delta*.3)-start[0],_spacing_bounds(pv)[1]+45-left)
                            current=[[(px+offset,py) for px,py in st] for st in v['strokes']]
                            if pv.get('separate_upper_branch') and any(_bridge_crosses_ink(st,pv['strokes'][1:],10) for st in current):
                                offset=max(offset,_ink_bounds(pv)[1]+45-left)
                                current=[[(px+offset,py) for px,py in st] for st in v['strokes']]
                            curve=_find_connection(_coarse([pv['strokes'][pv['exit_stroke']]])[0],_coarse([current[v['entry_stroke']]])[0],_coarse(pv['strokes']+current))
                            dx=start[0]+offset-end[0]
                            link_cost=delta/500*.8+dx/500*.45+(0 if curve else 5.0)
                            links[cache_key]=(offset,link_cost)
                        offset,link_cost=links[cache_key];x=previous[2]+offset;penalty+=link_cost
                    if key in font['composition_policy'].get('direct_pair_priority_v64',[]):penalty-=1.4
                    if v.get('derived_pair_keys'):penalty-=2.2
                    if key=='га' and i+size==len(word):penalty-=.25
                    form=dict(v)
                    state=(score+penalty,placed+[(key,form,x,0)])
                    dest=beams.setdefault(i+size,[]);dest.append(state)
                    dest.sort(key=lambda item:item[0]);del dest[5:]
    cache['alternatives'][word]=[p for _,p in beams.get(len(word),[])]
    result=beams[len(word)][0][1] if beams.get(len(word)) else None
    if len(cache['words'])>256:
        cache['words'].clear();cache['alternatives'].clear();cache['refined'].clear()
    cache['words'][word]=result
    return result


def layout(text,font,use_ligatures=True,seed=None):
    if not use_ligatures or not font.get('contextual_fragments'):return _legacy_layout(text,font,use_ligatures,seed)
    tokens=re.findall(r'\s+|[^\s]+',text)
    plans={word:_plan_word(word,font) for word in tokens if not word.isspace()}
    if not any(plans.values()):return _legacy_layout(text,font,use_ligatures,seed)
    x=y=0;placed=[];rng=random.Random(seed);uses={};word_index=0
    for token in tokens:
        if token.isspace():
            for ch in token:
                if ch=='\n':x=0;y+=1700
                elif ch=='\t':x+=1600
                else:x+=400
            continue
        plan=plans[token]
        word=plan if plan else _legacy_layout(token,font,True,seed,rng,uses)
        for key,v,ox,oy in word:
            v=dict(v);v['composition_word_id']=word_index
            placed.append((key,v,ox+x,oy+y))
        word_index+=1
        if word:x+=word[-1][2]+word[-1][1]['advance']
    return placed

def _smooth(points):
    # Two corner-cutting passes soften tablet quantization while keeping endpoints.
    for _ in range(2):
        out=[points[0]]
        for a,b in zip(points,points[1:]):
            out.extend([(a[0]*.75+b[0]*.25,a[1]*.75+b[1]*.25),(a[0]*.25+b[0]*.75,a[1]*.25+b[1]*.75)])
        out.append(points[-1]);points=out
    return points

def _bridge_crosses_ink(bridge,ink_paths,tolerance=25):
    """Reject proper crossings away from the two intended attachment points."""
    start,end=bridge[0],bridge[-1]
    bridge_box=(min(p[0] for p in bridge),min(p[1] for p in bridge),max(p[0] for p in bridge),max(p[1] for p in bridge))
    candidates=[]
    for ink in ink_paths:
        bounds=(min(p[0] for p in ink),min(p[1] for p in ink),max(p[0] for p in ink),max(p[1] for p in ink))
        if not (bridge_box[2]<bounds[0] or bridge_box[0]>bounds[2] or bridge_box[3]<bounds[1] or bridge_box[1]>bounds[3]):candidates.append(ink)
    for a,b in zip(bridge,bridge[1:]):
        ax,ay=a;bx,by=b;rx,ry=bx-ax,by-ay
        for ink in candidates:
            for c,d in zip(ink,ink[1:]):
                if max(ax,bx)<min(c[0],d[0]) or min(ax,bx)>max(c[0],d[0]) or max(ay,by)<min(c[1],d[1]) or min(ay,by)>max(c[1],d[1]):continue
                sx,sy=d[0]-c[0],d[1]-c[1];denom=rx*sy-ry*sx
                if abs(denom)<1e-8:continue
                qx,qy=c[0]-ax,c[1]-ay;t=(qx*sy-qy*sx)/denom;u=(qx*ry-qy*rx)/denom
                if 1e-7<t<1-1e-7 and 1e-7<u<1-1e-7:
                    point=(ax+t*rx,ay+t*ry)
                    if min(math.dist(point,start),math.dist(point,end))>tolerance:return True
    return False

def _end_direction(points,at_start=False):
    ordered=points if at_start else list(reversed(points))
    origin=ordered[0];candidate=ordered[-1]
    for point in ordered[1:]:
        candidate=point
        if math.dist(origin,point)>=70:break
    vector=(candidate[0]-origin[0],candidate[1]-origin[1]) if at_start else (origin[0]-candidate[0],origin[1]-candidate[1])
    length=math.hypot(*vector)
    return (vector[0]/length,vector[1]/length) if length else (1,0)

def _reference_layout(text,font,use_ligatures=True,seed=None):
    """Use complete source words explicitly; unseen words use the old renderer.

    Words are matched exactly, including case. Source punctuation is standalone.
    No strokes are joined across token boundaries in this optional mode.
    """
    samples=font.get("reference_word_samples",{})
    if not samples:raise ValueError("This font has no whole-word reference samples")
    metrics=font.get("reference_word_metrics",{})
    rng=random.Random(seed);uses={};x=y=0.0;records=[];previous_punctuation=False
    for token in re.findall(r"\s+|[^\W\d_]+|\d+|[^\s]",text,re.UNICODE):
        if token.isspace():
            for ch in token:
                if ch=="\n":x=0;y+=metrics.get("line_advance",2100)
                elif ch=="\t":x+=4*metrics.get("space_advance",650)
                else:x+=metrics.get("space_advance",650)
            previous_punctuation=False
            continue
        punctuation=not token.isalpha()
        if records and records[-1]["y"]==y and (punctuation or previous_punctuation):
            x+=metrics.get("punctuation_gap",100)
        choices=samples.get(token)
        if choices:
            v=rng.choice(choices) if seed is not None else choices[uses.get(token,0)%len(choices)]
            uses[token]=uses.get(token,0)+1
            records.append({"key":token,"variant":v,"x":x,"y":y,"reference":True})
            x+=v["advance"]
        else:
            # Keep established letter/pair rules for every unknown word.
            paths=stroke_paths(token,font,use_ligatures,seed)
            left=min(px for st in paths for px,py in st)
            right=max(px for st in paths for px,py in st)
            records.append({"key":token,"paths":[[(px-left,py) for px,py in st] for st in paths],
                            "x":x,"y":y,"reference":False})
            x+=right-left
        previous_punctuation=punctuation
    return records

def _reference_paths(records):
    paths=[]
    for record in records:
        ox,oy=record["x"],record["y"]
        if record["reference"]:
            # Source order is retained. No corner cutting or synthetic bridges.
            paths.extend([[(px+ox,-py+oy) for px,py in st] for st in record["variant"]["strokes"]])
        else:
            paths.extend([[(px+ox,py+oy) for px,py in st] for st in record["paths"]])
    return paths

OVERLAP_ENABLED = True
RETRY_FORMS = True
OVERLAP_TRACE = []
_OVERLAP_ENGINES = []
def _overlap_engine(font):
    for engine in _OVERLAP_ENGINES:
        if engine.font is font:return engine
    from . import overlap_join
    from types import SimpleNamespace
    engine=overlap_join.Engine(font,SimpleNamespace(_prepare_form=_prepare_form,_bridge_crosses_ink=_bridge_crosses_ink));_OVERLAP_ENGINES.append(engine)
    if len(_OVERLAP_ENGINES)>2:del _OVERLAP_ENGINES[0]
    return engine

def _stroke_paths_impl(text,font,use_ligatures=True,seed=None,use_reference_words=False):
    if use_reference_words:return _reference_paths(_reference_layout(text,font,use_ligatures,seed))
    paths=[];previous=None;last_origin=None;previous_key=None;last_word_id=None;word_path_start=0
    shift_x=0; last_line=None
    placed=layout(text,font,use_ligatures,seed)
    for index,(key,v,ox,oy) in enumerate(placed):
        if oy!=last_line:shift_x=0;last_line=oy
        ox+=shift_x
        word_id=v.get('composition_word_id')
        if word_id is not None and word_id!=last_word_id:
            previous=None;last_origin=None;word_path_start=len(paths)
        last_word_id=word_id
        main=v.get('entry_stroke',_main_stroke(v))
        transformed=[[(x+ox,-y+oy) for x,y in (st if v.get('natural_fragment') else _smooth(st))] for st in v["strokes"]]
        current=transformed[main];start=current[0]
        # Join only neighboring main strokes near the same line. Never cross spaces.
        if previous is not None and last_origin is not None and oy==last_origin[1] and (v.get('compatibility_plan') or ox-last_origin[0]<last_origin[2]+300):
            end=paths[previous][-1];dx=start[0]-end[0];dy=start[1]-end[1]
            profile=_transition(font,previous_key,key)
            if v.get('compatibility_plan'):
                joined=None
                if not PAIR_FIRST and OVERLAP_ENABLED and previous_key and previous_key[-1:] and key[:1] and word_id==last_word_id:
                    # Coordinates are screen-space; remove line offset so the
                    # pair template and letter bodies share baseline zero.
                    local=lambda st:[(px,py-oy) for px,py in st]
                    others=[local(st) for j,st in enumerate(paths[word_path_start:],word_path_start) if j!=previous]
                    joined=_overlap_engine(font).join(local(paths[previous]),local(current),previous_key[-1]+key[0],others)
                    if joined is None and RETRY_FORMS:
                        # Search alternative right-hand forms after a failed overlap,
                        # rather than immediately drawing a synthetic bridge.
                        engine=_overlap_engine(font)
                        spacing_rejected=engine.last_rejected_clearance
                        bank=_composition_cache(font)['forms'].get(key,[])
                        last=index+1==len(placed) or placed[index+1][1].get('composition_word_id')!=word_id
                        candidates=[]
                        for alt in bank:
                            alt=_boundary_form(key,alt,False,last)
                            if alt['_form_id']==v['_form_id'] or len(alt['strokes'])!=len(v['strokes']):continue
                            if abs(alt['advance']-v['advance'])>max(180,v['advance']*.22):continue
                            amain=alt['entry_stroke']
                            atr=[[(x+ox,-y+oy) for x,y in (st if alt.get('natural_fragment') else _smooth(st))] for st in alt['strokes']]
                            attempt=_overlap_engine(font).join(local(paths[previous]),local(atr[amain]),previous_key[-1]+key[0],others)
                            if attempt:
                                out1,d1,chg1,rec1=attempt
                                if any(_bridge_crosses_ink([(px,py+oy) for px,py in chg1],[[(px+d1,py) for px,py in st]],35) for j,st in enumerate(atr) if j!=amain):continue
                                # Preserve a good prefix and avoid a locally good
                                # alternate that leaves another awkward join.
                                next_ok=last
                                if not last and alt['exit_stroke']==amain:
                                    nk,nv,nx,ny=placed[index+1]
                                    nx+=shift_x+d1+alt['advance']-v['advance']
                                    ns=nv['strokes'][nv['entry_stroke']]
                                    nr=[(px+nx,-py) for px,py in (ns if nv.get('natural_fragment') else _smooth(ns))]
                                    next_ink=[[(px+nx,-py) for px,py in (st if nv.get('natural_fragment') else _smooth(st))] for st in nv['strokes']]
                                    next_bridge=bool(_find_connection(out1,nr,[out1]+others+next_ink))
                                    next_ok=bool(engine.join(out1,nr,key[-1]+nk[0],others))
                                    if not next_ok:
                                        # See whether the next fragment can itself
                                        # be reselected at the next iteration.
                                        nlast=index+2==len(placed) or placed[index+2][1].get('composition_word_id')!=word_id
                                        for na in _composition_cache(font)['forms'].get(nk,[]):
                                            na=_boundary_form(nk,na,False,nlast)
                                            if na['_form_id']==nv['_form_id'] or len(na['strokes'])!=len(nv['strokes']):continue
                                            if abs(na['advance']-nv['advance'])>max(180,nv['advance']*.22):continue
                                            ns=na['strokes'][na['entry_stroke']]
                                            nr=[(px+nx,-py) for px,py in (ns if na.get('natural_fragment') else _smooth(ns))]
                                            if engine.join(out1,nr,key[-1]+nk[0],others):next_ok=True;break
                                if not next_ok and not (spacing_rejected and alt['exit_stroke']==amain and next_bridge):continue
                                candidates.append((sum(rec1['rms'])+abs(d1)*.045+(0 if next_ok else 50),attempt,alt,atr,amain))
                        if candidates:
                            _,joined,alt,transformed,main=min(candidates,key=lambda x:x[0])
                            shift_x+=alt['advance']-v['advance'];v=alt;current=transformed[main]
                            joined[3]['reselected_right']=v['_form_id']
                if joined:
                    out,delta,changed,record=joined
                    # Check detached current strokes after the proposed shift.
                    shifted=[[(px+delta,py) for px,py in st] for st in transformed]
                    if any(_bridge_crosses_ink([(px,py+oy) for px,py in changed],[st],35) for j,st in enumerate(shifted) if j!=main):joined=None
                if joined:
                    paths[previous]=[(px,py+oy) for px,py in out]
                    transformed=shifted;current=transformed[main];ox+=delta;shift_x+=delta
                    current_index=previous
                    record.update({'left':previous_key,'right':key,'word_id':word_id,'changed':[(px,py+oy) for px,py in changed]});OVERLAP_TRACE.append(record)
                    curve=None
                else:curve=_find_connection(paths[previous],current,paths[word_path_start:]+transformed)
                if joined:pass
                elif curve:
                    paths[previous].extend(curve[1:]+current[1:]);current_index=previous
                else:
                    paths.append(current);current_index=len(paths)-1
            # Expanded joins require an explicitly reviewed letter boundary.
            contextual=v.get('composition_active',False)
            max_dx=440 if profile or contextual else 180
            max_dy=550 if profile or contextual else 200
            if v.get('compatibility_plan'):pass
            elif 0<=dx<=max_dx and abs(dy)<=max_dy:
                c1=(end[0]+dx*.45,end[1]);c2=(start[0]-dx*.45,start[1])
                if profile.get("tangent_join") or contextual:
                    outgoing=_end_direction(paths[previous]);incoming=_end_direction(current,True)
                    handle=min(110,math.hypot(dx,dy)*.36,dx*.45)
                    c1=(end[0]+max(.2,outgoing[0])*handle,end[1]+outgoing[1]*handle)
                    c2=(start[0]-max(.2,incoming[0])*handle,start[1]-incoming[1]*handle)
                bridge=[]
                for k in range(1,13):
                    t=k/12;bridge.append(tuple((1-t)**3*end[j]+3*(1-t)**2*t*c1[j]+3*(1-t)*t*t*c2[j]+t**3*start[j] for j in (0,1)))
                prior_ink=paths[word_path_start:] if contextual else paths
                if (contextual or profile.get("clear_ink") or profile.get("tangent_join")) and _bridge_crosses_ink([end]+bridge,prior_ink+transformed):
                    paths.append(current);current_index=len(paths)-1
                else:
                    paths[previous].extend(bridge+current[1:]);current_index=previous
            else:paths.append(current);current_index=len(paths)-1
        else:paths.append(current);current_index=len(paths)-1
        stroke_indices={main:current_index}
        for i,st in enumerate(transformed):
            if i!=main:
                paths.append(st);stroke_indices[i]=len(paths)-1
        exit_index=v.get('contextual_exit_stroke',v.get('exit_stroke',main)) if v.get('composition_active') else v.get('exit_stroke',main)
        previous=stroke_indices[exit_index];last_origin=(ox,oy,v["advance"]);previous_key=key
    return paths

def _reposition_plan(plan):
    out=[]
    for key,v,_,_ in plan:
        x=0
        if out:
            _,pv,px,_=out[-1]
            end=pv['strokes'][pv['exit_stroke']][-1];start=v['strokes'][v['entry_stroke']][0]
            left,_=_spacing_bounds(v);delta=abs(end[1]-start[1])
            x=px+max(end[0]+55+min(160,delta*.3)-start[0],_spacing_bounds(pv)[1]+45-left)
            if pv.get('separate_upper_branch'):
                x=max(x,px+_ink_bounds(pv)[1]+45-left)
        out.append((key,v,x,0))
    return out

def _refine_direct_plan(word,font,seed):
    # Only refine plans with an actual unexpected pen lift. Test complete words,
    # not just the local connector, and retain every chosen priority pair.
    cache=_composition_cache(font);plan=_plan_word(word,font)
    if not plan or word in cache['refined']:return
    cache['refined'].add(word)
    wanted=set(font['composition_policy'].get('direct_pair_priority_v64',[]))
    locked={k for k,_,_,_ in plan if k in wanted}|{z for _,v,_,_ in plan for z in v.get('derived_pair_keys',[])}
    if not locked:return
    def evaluate(p):
        cache['words'][word]=p;start=len(OVERLAP_TRACE)
        try:paths=_stroke_paths_impl(word,font,True,seed)
        finally:del OVERLAP_TRACE[start:]
        expected=1+sum(len(v['strokes'])-1 for _,v,_,_ in p)
        excess=max(0,len(paths)-expected)
        return excess,len(paths)
    best=plan;bestscore=evaluate(plan)
    if bestscore[0]==0:return
    # Prefer the same segmentation. A trial replaces only one source form and
    # recalculates its complete word geometry, so downstream joins are checked.
    trials=[]
    for i,(k,v,x,y) in enumerate(plan):
        bank=cache['forms'].get(('start',k) if i==0 else k,[])
        for a in bank[:8]:
            a=_boundary_form(k,a,i==0,i==len(plan)-1)
            if a['_form_id']==v['_form_id'] or len(a['strokes'])!=len(v['strokes']):continue
            if abs(a['advance']-v['advance'])>max(180,v['advance']*.28):continue
            q=list(plan);q[i]=(k,a,x,y);trials.append(_reposition_plan(q))
    trials+=cache['alternatives'].get(word,[])
    try:
        for q in trials:
            if not locked.issubset({k for k,_,_,_ in q}|{z for _,v,_,_ in q for z in v.get('derived_pair_keys',[])}):continue
            score=evaluate(q)
            if score<bestscore:best,bestscore=q,score
            if bestscore[0]==0:break
    finally:cache['words'][word]=best

SOURCE_CHAIN_ENABLED=True
SOURCE_CHAIN_TRACE=[]
_SOURCE_CHAIN_ENGINES=[]
def _source_chain_paths(text,font,seed=None):
    from . import source_chain
    engine=next((e for e in _SOURCE_CHAIN_ENGINES if e.font is font),None)
    if engine is None:
        engine=source_chain.Engine(font,sys.modules[__name__]);_SOURCE_CHAIN_ENGINES.append(engine)
        if len(_SOURCE_CHAIN_ENGINES)>2:del _SOURCE_CHAIN_ENGINES[0]
    result=[];x=y=0.
    for tok in re.findall(r'\s+|[^\s]+',text):
        if tok.isspace():
            for ch in tok:
                if ch=='\n':x=0.;y+=1700
                elif ch=='\t':x+=1600
                else:x+=400
            continue
        composed=engine.word(tok) if all(ch in font['glyphs'] for ch in tok) else None
        if composed:
            paths,rec=composed;SOURCE_CHAIN_TRACE.append(rec)
            paths=[[(px,-py) for px,py in p] for p in paths]
        else:
            paths=_stroke_paths_impl(tok,font,True,seed);SOURCE_CHAIN_TRACE.append({'word':tok,'legacy_fallback':True})
        lo=min(px for st in paths for px,py in st);hi=max(px for st in paths for px,py in st)
        result.extend([[(px-lo+x,py+y) for px,py in st] for st in paths]);x+=hi-lo+70
    return result

def stroke_paths(text,font,use_ligatures=True,seed=None,use_reference_words=False):
    if font.get('punctuation_profile',{}).get('enabled'):
        from .punctuation import SUPPORTED,mixed_paths
        if any(ch in SUPPORTED for ch in text):
            return mixed_paths(text,font,lambda word:stroke_paths(word,font,use_ligatures,seed,use_reference_words))
    if PAIR_FIRST and SOURCE_CHAIN_ENABLED and use_ligatures and not use_reference_words:return _source_chain_paths(text,font,seed)
    if not PAIR_FIRST and use_ligatures and not use_reference_words and font.get('composition_policy',{}).get('direct_pair_priority_v64'):
        targets=font['composition_policy']['direct_pair_priority_v64']
        for word in dict.fromkeys(re.findall(r'[^\s]+',text)):
            if any(k in word for k in targets):_refine_direct_plan(word,font,seed)
    return _stroke_paths_impl(text,font,use_ligatures,seed,use_reference_words)

def render(text,font,height_mm=5,use_ligatures=True,seed=None,use_reference_words=False):
    if not 0.1<=height_mm<=100:raise ValueError("height_mm must be in [0.1, 100]")
    records=_reference_layout(text,font,use_ligatures,seed) if use_reference_words else None
    paths=_reference_paths(records) if records is not None else stroke_paths(text,font,use_ligatures,seed);xs=[];ys=[]
    for path in paths:
        for x,y in path:xs.append(x);ys.append(y)
    if not paths:raise ValueError("No drawable letters")
    pad=70;left=min(xs)-pad;top=min(ys)-pad;width=max(xs)-left+pad;height=max(ys)-top+pad;scale=height_mm/font["x_height"]
    root=ET.Element("svg",xmlns="http://www.w3.org/2000/svg",width=f"{width*scale:.4f}mm",height=f"{height*scale:.4f}mm",viewBox=f"{left} {top} {width} {height}")
    ET.SubElement(root,"title").text=text
    pen_width=font.get('punctuation_profile',{}).get('stroke_width',12)
    g=ET.SubElement(root,"g",fill="none",stroke="black",**{"stroke-width":str(pen_width),"stroke-linecap":"round","stroke-linejoin":"round"})
    if records is not None:
        for record in records:
            if record["reference"]:
                v=record["variant"];a,b,c,d,tx,ty=v["source_transform"]
                # Source SVG is Y-down; font strokes are Y-up. Retain the exact
                # cubic source, applying the corresponding SVG-space transform.
                matrix=f"matrix({a:.12g} {-b:.12g} {c:.12g} {-d:.12g} {tx+record['x']:.12g} {record['y']-ty:.12g})"
                # Imported references use a uniform scale. SVG scales stroke
                # widths with the path too, so compensate in source units.
                source_width=pen_width/math.hypot(a,b)
                for source in v["source_cubic_paths"]:ET.SubElement(g,"path",d=source,transform=matrix,**{"stroke-width":f"{source_width:.12g}"})
            else:
                for points in record["paths"]:
                    ET.SubElement(g,"path",d="M "+" L ".join(f"{x+record['x']:.4f},{y+record['y']:.4f}" for x,y in points))
    else:
        for points in paths:ET.SubElement(g,"path",d="M "+" L ".join(f"{x:.4f},{y:.4f}" for x,y in points))
    return ET.tostring(root,encoding="utf-8",xml_declaration=True)
