import hashlib, io, json, os, re, subprocess, tempfile, time, warnings, zipfile
from pathlib import Path
from PIL import Image, ImageOps

ROOT = Path('library')
AUDIO_ROOT = Path('audio')
AUDIO_CATEGORIES = ['القرآن','الأدعية','الزيارات','الأذان','أخرى']
CATEGORIES = ['أدعية','القرآن','صباح الخير','مساء الخير','الجمعة','أذكار','الصلوات','روحانيات','مناسبات دينية','خلفيات الهاتف']
VIRTUAL = {'الكل','المكتبة','مكتبة التحميلات','تصاميمي','المفضلة','مضاف حديثاً','تصاميم الموسم','مختارات لك'}
SAFE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
HEX = re.compile(r'[a-f0-9]{64}\Z')
MIB = 1024 * 1024
MIN_EXISTING = 111  # حماية المكتبة الحالية من الرجوع إلى فهرس قديم
EXT = {'.jpg','.jpeg','.png','.webp','.bmp','.tif','.tiff','.gif'}
Image.MAX_IMAGE_PIXELS = 40_000_000
warnings.simplefilter('error', Image.DecompressionBombWarning)

def require(ok, message):
    if not ok: raise ValueError(message)

def digest(data): return hashlib.sha256(data).hexdigest()

def run(*args):
    return subprocess.check_output(args, text=True).strip()

def validate(m, minimum=0):
    require(m.get('schema') == 1 and type(m.get('version')) is int and 0 < m['version'] < 2147483647, 'Invalid manifest schema/version')
    rows = m.get('designs')
    require(isinstance(rows,list) and minimum <= len(rows) <= 5000, f'Manifest count must be {minimum}..5000; refusing to overwrite an older library')
    ids, paths, sizes = set(), set(), {}
    for d in rows:
        for k in ('id','category','title','text','file','tag','pack','sha256'):
            require(isinstance(d.get(k),str), f'Missing or invalid {k}')
        require(d['id'].strip() and d['id'] not in ids, 'Duplicate/empty id'); ids.add(d['id'])
        for k in ('file','tag','pack'):
            require(SAFE.fullmatch(d[k]), f'Unsafe {k}')
        require(d['file'].endswith('.webp') and d['pack'].endswith('.zip'), 'Invalid asset extension')
        key = (d['tag'],d['pack'],d['file']); require(key not in paths,'Duplicate asset path'); paths.add(key)
        require(HEX.fullmatch(d['sha256']) and type(d.get('bytes')) is int and 1 <= d['bytes'] <= 12*MIB,'Invalid hash/size')
        require(sizes.setdefault(d['sha256'],d['bytes']) == d['bytes'],'Conflicting hash sizes')
        thumb = d.get('thumbnail',''); require(isinstance(thumb,str) and (not thumb or SAFE.fullmatch(thumb)), 'Invalid thumbnail')
    return m

def category_ok(c):
    return bool(c.strip()) and c == c.strip() and c not in VIRTUAL and not c.startswith('.') and not any(x in c for x in ('/','\\','\x00','\n','\r')) and len(c.encode('utf-8')) <= 240

def folders(m):
    for cat in sorted(set(CATEGORIES) | {d['category'] for d in m['designs']}):
        if not category_ok(cat):
            print('Skipping non-folder category:', repr(cat)); continue
        p = ROOT/cat
        require(not ROOT.is_symlink() and not p.is_symlink(), 'Symlink not allowed')
        p.mkdir(parents=True, exist_ok=True)
        marker = p/'.gitkeep'
        require(not marker.is_symlink(),'Symlink not allowed')
        marker.touch(exist_ok=True)

def convert(raw):
    with Image.open(io.BytesIO(raw)) as original:
        require(not getattr(original,'is_animated',False),'Animated images are not supported; upload a still image')
        im = ImageOps.exif_transpose(original)
        im = im.convert('RGBA' if 'A' in im.getbands() or 'transparency' in im.info else 'RGB')
        im.thumbnail((2400,2400), Image.Resampling.LANCZOS)
        output = io.BytesIO(); im.save(output,'WEBP',quality=90,method=6)
        data = output.getvalue(); require(0 < len(data) <= 12*MIB,'Converted image too large')
        # Thumb is made from the published image, matching its appearance.
        with Image.open(io.BytesIO(data)) as small:
            small.thumbnail((360,480),Image.Resampling.LANCZOS)
            t = io.BytesIO(); small.save(t,'WEBP',quality=75)
        thumb = t.getvalue(); require(0 < len(thumb) <= 512*1024,'Thumbnail too large')
        return data, thumb

def managed(d):
    return d['id'] == 'auto-'+d['sha256'] and isinstance(d.get('sourceSha256'),str) and bool(HEX.fullmatch(d['sourceSha256']))

def catalog(m):
    state=m.get('miqatAutomation',{})
    require(isinstance(state,dict),'Invalid automation state')
    retired=state.get('retired',[])
    require(isinstance(retired,list),'Invalid retired designs')
    validate(dict(m,designs=m['designs']+retired),MIN_EXISTING)
    return retired

def metadata(p):
    side = p.with_name(p.name+'.json')
    if not side.exists(): return {}
    require(side.is_file() and not side.is_symlink() and side.stat().st_size <= 16384, f'Invalid metadata: {side}')
    m=json.loads(side.read_text(encoding='utf-8'))
    require(isinstance(m,dict),'Metadata must be an object')
    for key,limit in [('title',160),('reader',160),('description',2000)]:
        if key in m: require(isinstance(m[key],str) and len(m[key])<=limit and not any(c in m[key] for c in ('\r','\n','\x00')),f'Invalid {key}: {side}')
    return m

def title_for(p, previous=None):
    custom=metadata(p).get('title','').strip()
    if custom: return custom
    if re.fullmatch(r'[a-fA-F0-9]{16,64}',p.stem): return (previous or {}).get('title') or p.parent.name
    return p.stem.replace('_',' ').replace('-',' ').strip()[:160] or p.parent.name

def audio_validate(rows):
    require(isinstance(rows,list) and len(rows)<=2000,'Invalid audio array')
    ids=set()
    for a in rows:
        require(isinstance(a,dict),'Invalid audio row')
        for k in ('id','category','tag','file','sha256'): require(isinstance(a.get(k),str),f'Invalid audio {k}')
        require(a['id'].strip() and a['id'] not in ids,'Duplicate audio ID'); ids.add(a['id'])
        require(SAFE.fullmatch(a['tag']) and SAFE.fullmatch(a['file']) and a['file'].endswith('.mp3'),'Invalid audio path')
        require(HEX.fullmatch(a['sha256']) and type(a.get('bytes')) is int and 0<a['bytes']<=200*MIB,'Invalid audio size/hash')
        require(isinstance(a.get('cover',''),str) and (not a.get('cover') or SAFE.fullmatch(a['cover'])),'Invalid audio cover')
        require(isinstance(a.get('title',''),str),'Invalid audio title')
    return rows

def audio_duration(p):
    result=json.loads(run('ffprobe','-v','error','-show_streams','-show_format','-of','json',str(p)))
    require(any(s.get('codec_type')=='audio' and s.get('codec_name')=='mp3' for s in result.get('streams',[])),f'Not an MP3: {p}')
    return max(0,round(float(result['format']['duration'])*1000))

def audio_cover(p):
    f=p.with_name(p.name+'.cover')
    if not f.exists(): return b''
    require(f.is_file() and not f.is_symlink() and 0<f.stat().st_size<=20*MIB,'Invalid cover')
    with Image.open(f) as im:
        im=ImageOps.exif_transpose(im).convert('RGB'); im.thumbnail((720,720),Image.Resampling.LANCZOS)
        out=io.BytesIO(); im.save(out,'WEBP',quality=82); return out.getvalue()

def build_audio(m, tag, root, allow_bulk, overrides=None):
    old=audio_validate(m.get('audio',[])); state=m.get('miqatAudioAutomation',{})
    retired=audio_validate(state.get('retired',[])); audio_validate(old+retired)
    def managed_audio(a): return a['id']=='audio-'+a['sha256'] and a.get('managedBy')=='folder'
    active={a['id']:a for a in old}; archive={a['id']:a for a in retired}
    managed={a['id']:a for a in old+retired if managed_audio(a)}
    legacy_hash={a['sha256'] for a in old+retired if not managed_audio(a)}
    files={}; paths={}; seen=set(); total=0
    if root.exists():
        require(root.is_dir() and not root.is_symlink(),'Invalid audio root')
        for cat in sorted(root.iterdir()):
            require(not cat.is_symlink(),'Symlink not allowed')
            if not cat.is_dir() or cat.name.startswith('.'): continue
            require(category_ok(cat.name),'Invalid audio category')
            for p in sorted(cat.iterdir()):
                require(not p.is_symlink(),'Symlink not allowed')
                if p.name.startswith('.') or p.name.endswith(('.json','.cover')): continue
                require(p.is_file() and p.suffix.lower()=='.mp3' and 0<p.stat().st_size<=200*MIB,f'Invalid audio source: {p}')
                raw=p.read_bytes(); sha=digest(raw); ident='audio-'+sha
                if sha in legacy_hash or ident in seen: continue
                seen.add(ident); paths[ident]=str(p.relative_to(root)); a=managed.get(ident); meta=metadata(p)
                cover=audio_cover(p); cover_hash=digest(cover) if cover else ''
                if a is None or a.get('coverSha256','')!=cover_hash:
                    filename=f'audio-{sha}.mp3'; covername=f'cover-{sha}.webp' if cover else ''
                    files[filename]=raw
                    if cover: files[covername]=cover
                    total+=len(raw)+len(cover); require(total<=500*MIB and len(files)<=200,'Split audio uploads: maximum 500 MiB new release')
                    a=dict(id=ident,sha256=sha,bytes=len(raw),file=filename,tag=tag,cover=covername,coverSha256=cover_hash,managedBy='folder',addedAt=(a or {}).get('addedAt',int(time.time()*1000)),durationMs=(a or {}).get('durationMs') or audio_duration(p))
                active[ident]=dict(a,title=title_for(p,a),category=cat.name,reader=meta.get('reader',''),description=meta.get('description',''))
                archive.pop(ident,None)
    missing=[i for i in managed if i in active and i not in seen]
    require(not missing or root.exists(),'Audio source folder missing; refusing to delete')
    require(len(missing)<=20 or allow_bulk,'More than 20 audio deletions; confirmation required')
    for i in missing: archive[i]=active.pop(i)
    admin_overrides(active, archive, overrides or {}, managed_audio)
    rows=list(active.values()); new_state=dict(retired=list(archive.values()),paths=paths)
    audio_validate(rows+new_state['retired'])
    return rows,new_state,files,rows!=old or (bool(managed or seen or state) and new_state!=state)


def admin_overrides(active, archive, overrides, is_managed):
    # Preserve historical records and immutable release assets; only change visibility/metadata.
    for ident, change in overrides.items():
        row = active.get(ident) or archive.get(ident)
        if row is None or is_managed(row): continue
        row = dict(row)
        if 'title' in change:
            title=change['title']; require(isinstance(title,str) and 0<len(title)<=160 and not any(c in title for c in '\r\n\x00'),'Invalid admin title'); row['title']=title
        if 'category' in change:
            require(category_ok(change['category']),'Invalid admin category'); row['category']=change['category']
        hidden=change.get('hidden',ident in archive)
        require(type(hidden) is bool,'Invalid admin visibility')
        active.pop(ident,None); archive.pop(ident,None)
        (archive if hidden else active)[ident]=row

def read_admin(path=Path('.miqat/admin.json')):
    if not path.exists(): return {'image':{},'audio':{}}
    require(path.is_file() and not path.is_symlink() and path.stat().st_size<=4*MIB,'Invalid admin state')
    state=json.loads(path.read_text(encoding='utf-8'))
    require(isinstance(state,dict),'Invalid admin state')
    for k in ('image','audio'):
        require(isinstance(state.get(k,{}),dict) and all(isinstance(v,dict) for v in state.get(k,{}).values()),'Invalid admin overrides')
    return state

def build(m, tag, out, root=ROOT, action='none', legacy_id='', new_title='', new_category='', allow_bulk=False, audio_root=AUDIO_ROOT, backfill=False, admin=None):
    validate(m); retired=catalog(m)
    all_rows=m['designs']+retired
    require(SAFE.fullmatch(tag) and all(d['tag'] != tag for d in all_rows),'Invalid/reused release tag')
    pack=f'designs-{tag}.zip'; require(SAFE.fullmatch(pack),'Pack name too long')
    active={d['id']:d for d in m['designs']}; archive={d['id']:d for d in retired}
    old_auto={d['id']:d for d in all_rows if managed(d)}
    by_source={d['sourceSha256']:d for d in old_auto.values()}
    by_sha={d['sha256']:d for d in old_auto.values()}
    require(len(by_source)==len(old_auto) and len(by_sha)==len(old_auto),'Ambiguous managed records')
    legacy=[d for d in all_rows if not managed(d)]
    legacy_hash={d['sha256'] for d in legacy}
    legacy_raw={d.get('sourceSha256') for d in legacy if d.get('sourceSha256')}
    require(action in ('none','delete','edit','restore'),'Invalid legacy action')
    if action!='none':
        require(legacy_id and legacy_id not in old_auto,'Use folder operations for automatically managed images')
        if action=='restore':
            require(legacy_id in archive,'Legacy ID not found in archive')
            active[legacy_id]=archive.pop(legacy_id)
        elif action=='delete':
            require(legacy_id in active,'Legacy ID not found in active catalog')
            archive[legacy_id]=active.pop(legacy_id)
        else:
            require(legacy_id in active,'Legacy ID not found in active catalog')
            require(new_title.strip() or new_category.strip(),'Enter a new title or category')
            d=dict(active[legacy_id])
            if new_title.strip():
                require(len(new_title.strip())<=160,'Title too long'); d['title']=new_title.strip()
            if new_category.strip():
                require(category_ok(new_category.strip()),'Invalid category'); d['category']=new_category.strip()
            active[legacy_id]=d
    # Scan complete checkout. Match by source bytes first, then published bytes.
    candidates={}; blobs={}; new_rows={}; skipped=0; total=0; now=int(time.time()*1000)
    require(root.is_dir() and not root.is_symlink(),'Library root missing or symlink')
    for cat in sorted(root.iterdir()):
        require(not cat.is_symlink(),'Symlink not allowed')
        if not cat.is_dir() or cat.name.startswith('.'): continue
        require(category_ok(cat.name),f'Invalid category folder: {cat.name}')
        for p in sorted(cat.iterdir()):
            require(not p.is_symlink(),'Symlink not allowed')
            if p.name.startswith('.') or p.name.endswith('.json'): continue
            require(not p.is_dir(),f'Upload directly inside the category, not a subfolder: {p}')
            if p.suffix.lower() not in EXT:
                if p.suffix.lower() in {'.md','.txt'}: continue
                raise ValueError(f'Unsupported file type: {p}')
            require(p.is_file() and 0 < p.stat().st_size <= 30*MIB,f'Invalid source size: {p}')
            raw=p.read_bytes(); source=digest(raw)
            if source in legacy_hash or source in legacy_raw: skipped+=1; continue
            d=by_source.get(source)
            if d is None:
                try: data,thumb=convert(raw)
                except Exception as e: raise ValueError(f'Image failed: {p}: {e}') from e
                sha=digest(data)
                if sha in legacy_hash: skipped+=1; continue
                d=by_sha.get(sha)
                if d is None:
                    f=f'miqat-{sha}.webp'; tf='thumb-'+f
                    d=dict(id='auto-'+sha,category=cat.name,title=title_for(p),text='',file=f,tag=tag,pack=pack,sha256=sha,bytes=len(data),addedAt=now,direct=True,thumbnail=tf,sourceSha256=source)
                    require(d['id'] not in active and d['id'] not in archive,'ID collision')
                    new_rows[d['id']]=d; by_sha[sha]=d
                    blobs[f]=(data,thumb); total+=len(data)
                    require(len(blobs)<=200 and total<=120*MIB,'Split uploads: maximum 200 new images / 120 MiB')
                by_source[source]=d
            candidates.setdefault(d['id'],[]).append((p,source))
    # Multiple copies: prefer the previously selected path; otherwise prefer matching metadata.
    paths={}
    prior_paths=m.get('miqatAutomation',{}).get('paths',{})
    require(isinstance(prior_paths,dict),'Invalid path state')
    for ident, choices in candidates.items():
        d=old_auto.get(ident) or new_rows[ident]
        chosen=min(choices,key=lambda x:(str(x[0].relative_to(root))!=prior_paths.get(ident),x[0].parent.name!=d['category'] or title_for(x[0],d)!=d['title'],str(x[0])))
        p,source=chosen; paths[ident]=str(p.relative_to(root)); skipped+=len(choices)-1
        # Keep asset references and ID stable, including after restore.
        active[ident]=dict(d,category=p.parent.name,title=title_for(p,d),sourceSha256=source,**({'description':metadata(p)['description']} if 'description' in metadata(p) else {}))
        archive.pop(ident,None)
    missing=[ident for ident in old_auto if ident in active and ident not in candidates]
    require(not missing or 'miqatAutomation' in m or allow_bulk,'First migration: managed source files missing; restore files or run with confirm_bulk_delete')
    require(len(missing)<=20 or allow_bulk,'More than 20 managed deletions; run manually with confirm_bulk_delete')
    for ident in missing: archive[ident]=active.pop(ident)
    admin_overrides(active, archive, (admin or {}).get('image',{}), managed)
    rows=list(active.values()); archived=list(archive.values())
    state=dict(retired=archived,paths=paths)
    old_ids={d['id']:d for d in m['designs']}
    added=sum(i not in old_ids for i in active); removed=sum(i not in active for i in old_ids)
    edited=sum(i in old_ids and (d['title'],d['category'])!=(old_ids[i]['title'],old_ids[i]['category']) for i,d in active.items())
    print(f'Added/restored: {added}; removed: {removed}; edited: {edited}; duplicates skipped: {skipped}; total: {len(rows)}')
    audio, audio_state, audio_files, audio_changed = build_audio(m,tag,audio_root,allow_bulk,(admin or {}).get('audio',{}))
    rows=[dict(d) for d in rows]
    filled=backfill_thumbnails(rows) if backfill else 0
    if rows==m['designs'] and state==m.get('miqatAutomation') and not audio_changed and not filled: return None
    new=dict(m,version=m['version']+1,designs=rows,miqatAutomation=state)
    if audio_changed or 'audio' in m: new['audio']=audio
    if audio_changed or 'miqatAudioAutomation' in m: new['miqatAudioAutomation']=audio_state
    validate(new); catalog(new)
    require(set(active).isdisjoint(archive),'Active/archive overlap')
    require({d['id'] for d in all_rows} <= set(active)|set(archive),'Catalog lost existing IDs')
    encoded=(json.dumps(new,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
    require(len(encoded)<=8*MIB,'Manifest exceeds app limit')
    out.mkdir(parents=True,exist_ok=False)
    if blobs:
        with zipfile.ZipFile(out/pack,'w',zipfile.ZIP_STORED) as z:
            for f,(data,thumb) in blobs.items():
                z.writestr(f,data); (out/f).write_bytes(data); (out/('thumb-'+f)).write_bytes(thumb)
        require((out/pack).stat().st_size<=128*MIB,'Pack exceeds app limit')
        with zipfile.ZipFile(out/pack) as z:
            require(z.testzip() is None,'Pack integrity failure')
            for f,(data,_) in blobs.items(): require(digest(z.read(f))==digest(data),'Pack checksum mismatch')
    for f,data in audio_files.items(): (out/f).write_bytes(data)
    (out/'manifest.json').write_bytes(encoded)
    lines=['MIQAT catalog — use legacy IDs in Actions (old designs only)', '']
    for status,group in [('ACTIVE',rows),('RETIRED',archived)]:
        lines.append(status)
        for d in sorted(group,key=lambda d:(d['category'],d['title'],d['id'])):
            lines.append(f'{d["category"]} | {d["title"]} | {d["id"]} | '+('folder' if managed(d) else 'legacy'))
        lines.append('')
    lines.append('AUDIO')
    for a in audio: lines.append(f'{a["category"]} | {a.get("title","")} | {a["id"]}')
    (out/'catalog.txt').write_text('\n'.join(lines),encoding='utf-8')
    return dict(added=added,removed=removed,edited=edited,total=len(rows),audio=len(audio),backfilled=filled)

def backfill_thumbnails(rows):
    missing=[d for d in rows if not d.get('thumbnail')]
    if not missing: return 0
    groups={}
    for d in missing: groups.setdefault((d['tag'],d['pack']),[]).append(d)
    filled=0
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)
        for (tag,pack), group in groups.items():
            dest=base/'pack'; dest.mkdir(exist_ok=True)
            run('gh','release','download',tag,'--pattern',pack,'--dir',str(dest),'--clobber')
            archive=dest/pack
            require(archive.stat().st_size<=128*MIB,'Old pack exceeds limit')
            assets={a['name']:a['size'] for a in json.loads(run('gh','release','view',tag,'--json','assets'))['assets']}
            pending=[]
            with zipfile.ZipFile(archive) as z:
                for d in group:
                    member=z.getinfo(d['file']); require(member.file_size==d['bytes']<=12*MIB,'Old image size mismatch')
                    data=z.read(member); require(digest(data)==d['sha256'],'Old image hash mismatch')
                    name='thumb-'+d['sha256']+'.webp'
                    if name not in assets and name not in pending:
                        with Image.open(io.BytesIO(data)) as im:
                            im.thumbnail((360,480),Image.Resampling.LANCZOS); im.save(dest/name,'WEBP',quality=75)
                        pending.append(name)
                    if name in assets: require(0<assets[name]<=512*1024,'Existing thumbnail size invalid')
                    d['thumbnail']=name; filled+=1
            for i in range(0,len(pending),30): run('gh','release','upload',tag,*[str(dest/n) for n in pending[i:i+30]])
            for f in dest.iterdir(): f.unlink()
    return filled

def latest():
    # Query GitHub live on the runner; never fall back to the bundled sample.
    rel = json.loads(run('gh','api',f"repos/{os.environ['GITHUB_REPOSITORY']}/releases/latest"))
    require(not rel['draft'] and not rel['prerelease'],'Latest release must be published and stable')
    return rel['tag_name']

def download_manifest(tag, dest):
    dest.mkdir(); run('gh','release','download',tag,'--pattern','manifest.json','--dir',str(dest))
    p = dest/'manifest.json'; require(p.stat().st_size <= 8*MIB,'Manifest too large')
    return p.read_bytes()

def main():
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp); old_tag = latest(); raw = download_manifest(old_tag,base/'current')
        m = validate(json.loads(raw)); catalog(m); print('Using live release:',old_tag,'with',len(m['designs']),'designs')
        folders(m)
        tag = f"miqat-v{m['version']+1}-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        out = base/'release'
        stats = build(m,tag,out,action=os.getenv('LEGACY_ACTION') or 'none',legacy_id=os.getenv('LEGACY_ID','').strip(),new_title=os.getenv('LEGACY_TITLE',''),new_category=os.getenv('LEGACY_CATEGORY',''),allow_bulk=os.getenv('CONFIRM_BULK','').lower()=='true',backfill=os.getenv('BACKFILL','').lower()=='true',admin=read_admin())
        if stats: folders(json.loads((out/'manifest.json').read_text()))
        # Commit category placeholders, including categories discovered in the live manifest.
        run('git','add','--','library')
        if subprocess.run(['git','diff','--cached','--quiet']).returncode == 1:
            run('git','config','user.name','github-actions[bot]')
            run('git','config','user.email','41898282+github-actions[bot]@users.noreply.github.com')
            run('git','commit','-m','MIQAT: prepare library categories')
            run('git','push','origin','HEAD:refs/heads/'+os.environ['DEFAULT_BRANCH'])
        if not stats:
            print('No catalog changes; no release created.'); return
        require(latest()==old_tag and download_manifest(old_tag,base/'check1')==raw,'Library changed; rerun to avoid losing designs')
        target = run('git','rev-parse','HEAD')
        run('gh','release','create',tag,'--draft','--target',target,'--title',f'MIQAT Studio | {m["version"]+1}','--notes',f'إضافة/استعادة: {stats["added"]}، حذف: {stats["removed"]}، تعديل: {stats["edited"]}، الإجمالي: {stats["total"]}، صوتيات: {stats["audio"]}، مصغرات قديمة: {stats["backfilled"]}.')
        # A failed upload leaves an unpublished draft; the previous live release remains active.
        files = sorted(out.iterdir())
        for group in range(0,len(files),30):
            run('gh','release','upload',tag,*map(str,files[group:group+30]))
        assets = json.loads(run('gh','release','view',tag,'--json','assets'))['assets']
        require({a['name']:a['size'] for a in assets} == {p.name:p.stat().st_size for p in files},'Uploaded asset list/size mismatch')
        require(latest()==old_tag and download_manifest(old_tag,base/'check2')==raw,'Library changed during upload; draft not published')
        run('gh','release','edit',tag,'--draft=false','--latest')
        print('Published:',tag)

if __name__ == '__main__': main()
