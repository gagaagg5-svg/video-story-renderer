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
    # FLAC concat demuxer needs identical channel layout, sample rate and bit depth.
    encode = ['-ar',str(RATE),'-ac','2','-sample_fmt','s16','-c:a','flac']
    silence = {}
    def gap(n):
        if n not in silence:
            file = work / f's{n}.flac'
            _run(['-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-af',f'atrim=end_sample={n}',*encode,str(file)])
            silence[n]=file.name
        return silence[n]
    for i,(pos,n,path,offset,skip,length,vol,fi,fo,loop) in enumerate(sorted(plan,key=lambda e:e[0])):
        progress('music',i,len(plan),'звуковой монтаж · '+Path(path).name)
        lane = next((ln for ln in lanes if ln[0]<=pos),None)
        if lane is None:
            lane=[0,[]]; lanes.append(lane)
        if pos>lane[0]:
            lane[1].append(gap(pos-lane[0]))
        # For looping inputs seek on the repeated stream; for ordinary clips seek
        # at the demuxer before decoding. Apply envelopes in cue-local time.
        args = ['-stream_loop','-1'] if loop else (['-ss',fmt(offset+skip)] if offset+skip else [])
        filters=['aresample=48000','aformat=channel_layouts=stereo']
        if loop and offset+skip:
            filters.append(f'atrim=start_sample={offset+skip}')
        filters += [f'atrim=end_sample={n}', 'asetpts=PTS-STARTPTS',f'apad=whole_len={n}',f'volume={vol/100:.8f}']
        # Start/end can fall inside a fade in a compressed preview.
        if fi or fo:
            f1 = f'clip((t+{fmt(skip)})/{fi:.9f},0,1)' if fi else '1'
            f2 = f'clip(({fmt(length-skip)}-t)/{fo:.9f},0,1)' if fo else '1'
            filters.append(f"volume='if(isnan(t),0,{f1}*{f2})':eval=frame")
        file=work / f'e{i}.flac'
        _run([*args,'-i',path,'-map','0:a:0','-af',','.join(filters),*encode,str(file)])
        lane[1].append(file.name); lane[0]=pos+n
    if not lanes:
        lanes=[[0,[]]]
    inputs=[]
    for j,(end,parts) in enumerate(lanes):
        # First input owns final duration. Other lanes end with their last cue.
        if j==0 and end<output_end:
            parts.append(gap(output_end-end))
        sheet=work/f'l{j}.ffconcat'
        sheet.write_text('ffconcat version 1.0\n'+''.join(f"file '{f}'\n" for f in parts),encoding='ascii')
        inputs += ['-f','concat','-safe','1','-i',str(sheet)]
    out=work/'mix.flac'
    graph=''.join(f'[{j}:a]' for j in range(len(lanes)))+f'amix=inputs={len(lanes)}:duration=first:normalize=0,alimiter=limit=0.98:level=0:latency=1[a]'
    _run([*inputs,'-filter_complex',graph,'-map','[a]',*encode,str(out)])
    return str(out)
