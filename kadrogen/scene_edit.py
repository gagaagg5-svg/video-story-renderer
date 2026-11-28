"""Typed video imports and independent audio cue sheet for manual projects."""
import csv
import math
import os
import subprocess
from pathlib import Path

RATE = 48000


def table(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        first = f.readline()
        f.seek(0)
        delimiter = max(',;\t', key=first.count)
        reader = csv.DictReader(f, delimiter=delimiter)
        for n, row in enumerate(reader, 2):
            if None in row:
                raise ValueError(f'{Path(path).name}, строка {n}: лишние значения.')
            yield n, {k.strip().lower(): (v or '').strip() for k, v in row.items()}


def number(v, label, low=0, high=float('inf')):
    try:
        x = float(str(v).replace(',', '.'))
        if not math.isfinite(x) or not low <= x <= high:
            raise ValueError()
        return x
    except (TypeError, ValueError):
        raise ValueError(f'{label}: неверное значение «{v}».') from None


def clip_settings(paths, csv_path, edit, intro=None):
    settings = {}
    rows = list(table(csv_path)) if csv_path and Path(csv_path).suffix.lower()=='.csv' else []
    if intro and len(rows)==len(paths)+1:
        effective = [intro, *paths]
    else:
        effective = paths
    for path, (_, row) in zip(effective, rows):
        if path != intro and Path(path).suffix.lower() not in ('.mp4','.mov','.webm','.mkv','.gif'):
            continue
        settings[path] = (row.get('motion',''), row.get('volume',''))
    chosen = {os.path.normcase(os.path.abspath(c['path'])): c for c in edit.get('clips', [])}
    result = {}
    for path in ([intro] if intro else []) + list(paths):
        c = chosen.get(os.path.normcase(os.path.abspath(path)), {})
        motion, volume = settings.get(path, ('',''))
        motion = c.get('motion') or motion.lower() or ('in' if c.get('kind')=='title' else 'none')
        volume = c.get('volume') if c.get('volume') not in (None,'') else volume
        if motion not in ('in','out','none'):
            raise ValueError(f'{Path(path).name}: motion = in, out или none.')
        result[path] = (motion, number(volume or 0, f'{Path(path).name}: громкость', 0,100))
    return result


def cues(path, assets, duration):
    if not path:
        return []
    if not os.path.isfile(path):
        raise ValueError('Не найден CSV музыки и звуков.')
    names = {}
    for p in assets:
        key = Path(p).name.casefold()
        if key in names and names[key] != p:
            raise ValueError('Два выбранных аудиофайла имеют одинаковое имя: '+Path(p).name)
        names[key] = p
    result = []
    for n, r in table(path):
        try:
            if not {'filename','start_seconds','duration_seconds'} <= r.keys():
                raise ValueError('нужны столбцы filename, start_seconds, duration_seconds.')
            name = r['filename']
            p = names.get(name.casefold()) or os.path.join(os.path.dirname(path),name)
            if not name or not os.path.isfile(p):
                raise ValueError(f'не найден «{name}». Добавьте файл звука или положите рядом с CSV.')
            start = number(r['start_seconds'], 'start_seconds')
            length = number(r['duration_seconds'], 'duration_seconds', 1/RATE)
            if start+length > duration+.001:
                raise ValueError('событие выходит за конец видео.')
            volume = number(r.get('volume') or 100,'volume',0,100)
            offset = number(r.get('source_seconds') or 0,'source_seconds')
            fi = number(r.get('fade_in') or 0, 'fade_in',0,length)
            fo = number(r.get('fade_out') or 0, 'fade_out',0,length)
            loop = (r.get('loop') or '0').lower()
            if loop not in ('0','1','true','false','yes','no'):
                raise ValueError('loop = 0 или 1.')
            result.append((p,start,length,volume,offset,fi,fo,loop in ('1','true','yes')))
        except ValueError as e:
            raise ValueError(f'{Path(path).name}, строка {n}: {e}') from None
    if not result:
        raise ValueError('CSV музыки и звуков пуст.')
    return result


def has_audio(path):
    import pipeline
    r = subprocess.run([pipeline.ffmpeg_bin('ffprobe'),'-v','error','-select_streams','a:0',
                        '-show_entries','stream=index','-of','csv=p=0',path],
                       capture_output=True,creationflags=pipeline.NO_WINDOW)
    if r.returncode:
        raise ValueError('Не удалось проверить звуковую дорожку: '+Path(path).name)
    return bool(r.stdout.strip())


def mix(work, voice, gain, events, windows, progress):
    """Stream bounded length files; late events cost no RAM-sized delay buffers."""
    from music_mix import _run
    work = Path(work)
    fmt = lambda n: f'{n/RATE:.9f}'
    plan = []
    output_end = 0
    for start, end in windows:
        a,b = round(start*RATE), round(end*RATE)
        for path, pos, length, vol, offset, fi, fo, loop in events:
            p,q = round(pos*RATE),round((pos+length)*RATE)
            lo,hi = max(a,p),min(b,q)
            if hi>lo and vol:
                plan.append((output_end+lo-a,hi-lo,path,round(offset*RATE),lo-p,q-p,vol,fi,fo,loop))
        if gain and b>a:
            plan.append((output_end,b-a,voice,a,0,b-a,gain,0,0,False))
        output_end += b-a
    lanes = []
    for cue in sorted(plan,key=lambda e:e[0]):
        pos,n = cue[:2]
        lane = next((ln for ln in lanes if ln[0]<=pos),None)
        if lane is None:
            lane=[0,[]]; lanes.append(lane)
        lane[1].append(cue); lane[0]=pos+n
    if not lanes:
        lanes=[[0,[]]]
    import contextlib, tempfile, threading
    import pipeline
    # One continuous PCM stream per lane. Each source is decoded with its own
    # headers. This avoids FLAC concatenation relying on block sizes from the
    # first (often very short) silence file. Only compressed lanes touch disk.
    zeros=bytes(65536)
    def silence(pipe,samples):
        size=samples*4
        while size>0:
            pipeline.check_cancel()
            k=min(size,len(zeros)); pipe.write(zeros[:k]); size-=k
    @contextlib.contextmanager
    def child(args, **streams):
        with tempfile.TemporaryFile() as log:
            proc=subprocess.Popen([pipeline.ffmpeg_bin(),'-nostdin','-y','-v','error',*args],
                                  stderr=log,creationflags=pipeline.NO_WINDOW,**streams)
            finished=threading.Event()
            def watch():
                while not finished.wait(.15):
                    if pipeline.CANCEL.is_set():
                        if proc.poll() is None: proc.kill()
                        return
            thread=threading.Thread(target=watch,daemon=True);thread.start()
            try:
                yield proc
                if proc.stdin: proc.stdin.close()
                code=proc.wait()
                pipeline.check_cancel()
                if code:
                    log.seek(0)
                    raise RuntimeError('Звуковой монтаж: '+log.read().decode(errors='replace')[-750:])
            finally:
                finished.set()
                if proc.poll() is None: proc.kill()
                proc.wait()
                if proc.stdout: proc.stdout.close()
                if proc.stdin and not proc.stdin.closed:
                    try: proc.stdin.close()
                    except BrokenPipeError: pass
                thread.join(timeout=2)
                pipeline.check_cancel()
    encode=['-ar',str(RATE),'-ac','2','-sample_fmt','s16','-c:a','flac']
    inputs=[]
    completed=0
    for j,(_,items) in enumerate(lanes):
        lane=work/f'l{j}.flac'
        with child(['-f','s16le','-ar',str(RATE),'-ac','2','-i','pipe:0',*encode,str(lane)],
                   stdin=subprocess.PIPE,stdout=subprocess.DEVNULL) as enc:
            end=0
            for pos,n,path,offset,skip,length,vol,fi,fo,loop in items:
                progress('sound_edit',completed,len(plan),'звуковой монтаж · '+Path(path).name)
                silence(enc.stdin,pos-end)
                args = ['-stream_loop','-1'] if loop else (['-ss',fmt(offset+skip)] if offset+skip else [])
                filters=['aresample=48000','aformat=channel_layouts=stereo']
                if loop and offset+skip:
                    filters.append(f'atrim=start_sample={offset+skip}')
                filters += [f'atrim=end_sample={n}', 'asetpts=PTS-STARTPTS',f'volume={vol/100:.8f}']
                if fi or fo:
                    f1 = f'clip((t+{fmt(skip)})/{fi:.9f},0,1)' if fi else '1'
                    f2 = f'clip(({fmt(length-skip)}-t)/{fo:.9f},0,1)' if fo else '1'
                    filters.append(f"volume='if(isnan(t),0,{f1}*{f2})':eval=frame")
                with child([*args,'-i',path,'-map','0:a:0','-af',','.join(filters),
                            '-ar',str(RATE),'-ac','2','-f','s16le','pipe:1'],
                           stdout=subprocess.PIPE) as dec:
                    written=0
                    while True:
                        block=dec.stdout.read(65536)
                        if not block: break
                        pipeline.check_cancel()
                        block=block[:max(0,4*n-written)]
                        enc.stdin.write(block)
                        written+=len(block)
                silence(enc.stdin,n-written//4)
                end=pos+n; completed+=1
            if j==0:
                silence(enc.stdin,output_end-end)
        inputs += ['-i',str(lane)]
    out=work/'mix.flac'
    graph=''.join(f'[{j}:a]' for j in range(len(lanes)))+f'amix=inputs={len(lanes)}:duration=first:normalize=0,alimiter=limit=0.98:level=0:latency=1[a]'
    _run([*inputs,'-filter_complex',graph,'-map','[a]',*encode,str(out)])
    return str(out)
