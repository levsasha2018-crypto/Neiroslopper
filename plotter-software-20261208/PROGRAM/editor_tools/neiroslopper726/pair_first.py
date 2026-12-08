"""Pair-first composition: preserve source pairs, minimize singletons."""
def plan(word,font,hw,cache):
    n=len(word)
    banks=cache.setdefault('pair_banks',{});links=cache.setdefault('pair_links',{})
    def forms(key,first,last):
        tag=(key,first,last)
        if tag in banks:return banks[tag]
        raw=list(font.get('contextual_fragments',{}).get(key,[]))
        raw+=list(font['glyphs'].get(key,[]) if len(key)==1 else font.get('ligatures',{}).get(key,[]))
        if len(key)==1 and font.get('clean_glyphs',{}).get(key):raw=list(font['clean_glyphs'][key])
        sources=font.get('composition_policy',{}).get('reviewed_pair_sources',{}).get(key)
        result=[]
        for i,src in enumerate(raw):
            if src.get('layout_excluded'):continue
            v=hw._prepare_form(key,src);v['_form_id']=f'pair:{key}:{i}'
            reviewed=hw._word_start_allowed(key,v)
            if first and len(key)==1 and not reviewed:continue
            if first and len(key)==2 and not reviewed and key[0]=='д':
                st=v['strokes'][v['entry_stroke']];left=min(x for x,y in st)
                if st[0][1]<280 or st[0][0]-left<45:continue
            v=hw._boundary_form(key,v,first,last);v['_form_id']+=f':{int(first)}{int(last)}'
            v['pair_first']=True
            calibrated=(v.get('natural_fragment') or v.get('body_band') or v.get('vertical_warp') or not any(c in 'бвдзруфцщ' for c in key))
            v['pair_calibration_unreviewed']=not bool(calibrated)
            v['pair_initial_unreviewed']=first and not reviewed
            cost=hw._form_cost(key,v)+ (0 if calibrated else 2.)
            if sources and v.get('source_file') not in sources:cost+=2.
            if first and not reviewed:cost+=.75
            if first and len(key)==2 and key[0] in 'кнптчшщыьр' and v['strokes'][v['entry_stroke']][0][1]<220:cost+=2.
            result.append((cost,v))
        result.sort(key=lambda t:t[0]);banks[tag]=result[:10];return banks[tag]
    def link(p,v):
        tag=(p['_form_id'],v['_form_id'])
        if tag in links:return links[tag]
        end=p['strokes'][p['exit_stroke']][-1];start=v['strokes'][v['entry_stroke']][0]
        left,_=hw._spacing_bounds(v);delta=abs(end[1]-start[1]);pr=hw._spacing_bounds(p)[1]
        base=max(end[0]+45+min(130,delta*.22)-start[0],pr+45-left)
        if p.get('separate_upper_branch'):base=max(base,hw._ink_bounds(p)[1]+45-left)
        pp=hw._coarse(p['strokes'],22);best=None
        for extra in (0,65,135):
            off=base+extra;q=[[(x+off,y) for x,y in st] for st in hw._coarse(v['strokes'],22)]
            c=hw._find_connection(pp[p['exit_stroke']],q[v['entry_stroke']],pp+q)
            dx=start[0]+off-end[0];score=(0 if c else 1,delta/500*.8+dx/500*.7+extra/500)
            if best is None or score<best[0]:best=(score,off)
            if c:break
        links[tag]=(best[1],*best[0]);return links[tag]
    # DP minimum number of singles, independent of geometry, before beam search.
    remaining=[float('inf')]*(n+1);remaining[n]=0
    for i in range(n-1,-1,-1):
        for size in (2,1):
            if i+size<=n and forms(word[i:i+size],i==0,i+size==n):remaining[i]=min(remaining[i],remaining[i+size]+(size==1))
    if remaining[0]==float('inf'):return None
    states={0:[((0,0,0.),[])]}
    for i in range(n):
        for score,placed in states.get(i,[]):
            for size in (2,1):
                if i+size>n or remaining[i] != remaining[i+size]+(size==1):continue
                key=word[i:i+size]
                for own,v in forms(key,i==0,i+size==n):
                    offset=0;bad=0;cost=own
                    if placed:
                        off,bad,jcost=link(placed[-1][1],v);offset=placed[-1][2]+off;cost+=jcost
                    rank=(score[0]+bad,score[1]+(size==1 and i!=0),score[2]+cost)
                    states.setdefault(i+size,[]).append((rank,placed+[(key,v,offset,0)]))
        for j in (i+1,i+2):
            if j not in states:continue
            best={}
            for rank,p in sorted(states[j],key=lambda t:t[0]):
                ident=p[-1][1]['_form_id']
                if ident not in best:best[ident]=(rank,p)
            states[j]=list(best.values())[:16]
    # Validate finalists using real, not downsampled strokes.
    best=None
    for rank,p in states.get(n,[]):
        paths=[];prev=None;breaks=0
        for k,v,x,_ in p:
            q=[[(a+x,-b) for a,b in (st if v.get('natural_fragment') else hw._smooth(st))] for st in v['strokes']]
            e=v['entry_stroke'];ex=v.get('contextual_exit_stroke',v['exit_stroke'])
            if prev is not None:
                c=hw._find_connection(paths[prev],q[e],paths+q)
                if c:paths[prev].extend(c[1:]+q[e][1:]);idx=prev
                else:breaks+=1;paths.append(q[e]);idx=len(paths)-1
            else:paths.append(q[e]);idx=len(paths)-1
            indices={e:idx}
            for j,st in enumerate(q):
                if j!=e:paths.append(st);indices[j]=len(paths)-1
            prev=indices[ex]
        final=(breaks,rank[1],rank[2])
        if best is None or final<best[0]:best=(final,p)
        if breaks==0 and rank[1]==0:break
    return best[1] if best else None
