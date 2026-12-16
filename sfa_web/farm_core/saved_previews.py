"""Read-only, bounded previews of application-owned samples and geometry.

No phone access, OCR, roster/log reads or persistence is performed here.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import math
import re
import warnings
import base64

from PIL import Image, ImageDraw, ImageFont
from .crops import PRESETS, CUSTOM

MAX_FILE = 8 * 1024 * 1024
MAX_JSON = 1024 * 1024
MAX_ITEMS = 2048
SCHEMATIC = '示意图（未保存原图）'


@dataclass(frozen=True)
class Preview:
    key: str
    group: str
    title: str
    detail: str
    path: object = None
    boundary: object = None
    shapes: tuple = ()
    pixels: bytes = b''
    pixel_size: tuple = ()


def _safe(path, boundary, limit):
    try:
        path, boundary = Path(path), Path(boundary)
        return (path.resolve().is_relative_to(boundary.resolve()) and
                path.is_file() and path.stat().st_size <= limit)
    except (OSError, ValueError, RuntimeError):
        return False


def _files(directory, pattern):
    try:
        # Only explicit application-owned directories; never recurse.
        return sorted(directory.glob(pattern))[:MAX_ITEMS]
    except OSError:
        return []


def _numbers(value, lengths):
    return (isinstance(value, (list, tuple)) and len(value) in lengths and
            all(type(v) in (int, float) and math.isfinite(v) and abs(v) < 100000
                for v in value))


def _json(path, boundary):
    if not _safe(path, boundary, MAX_JSON):
        return None
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def entries(data, root):
    """Return immutable catalog entries. Keys survive sorting and refreshes."""
    data, root = Path(data), Path(root)
    result = []
    names = {value[1]: name for name, value in PRESETS.items()}
    def image(path, boundary, group, title, detail=''):
        if not path.exists():
            return
        relative = str(path.relative_to(boundary)).replace('\\', '/')
        result.append(Preview(group + ':' + relative, group, title,
                              (detail + '\n' + str(path)).strip(), path, boundary))
    for name, (_, filename) in PRESETS.items():
        image(root/'assets'/'farm'/filename, root, '内置播种样本', name)
        image(data/'farm_crop_templates'/filename, data, '本机播种样本', name,
              '本机覆盖样本，优先于内置样本')
    image(data/'farm_custom_seed.png', data, '本机播种样本', CUSTOM)
    for folder, group in [('friend_crop_templates', '成熟期采集样本'),
                           ('high_friends/growth_samples', '成长期采集样本')]:
        base = data/folder
        for directory in (base, base/'named'):
            for path in _files(directory, '*.png'):
                title = names.get(path.name, '自定义采集作物' if path.name == 'custom.png'
                                  else path.stem.removeprefix('crop-'))
                image(path, data, group, title)
    for path in _files(data/'high_friends', 'planet-*.png'):
        image(path, data, '高阶星球样本', '星球样本 ' + path.stem[-8:])
    crop_hashes = {hashlib.sha256(n.encode()).hexdigest()[:24]: n
                   for n in (*PRESETS, CUSTOM)}
    for path in _files(data/'page_positions', '*.png'):
        if re.fullmatch(r'[0-9a-f]{64}-[0-9a-f]{24}', path.stem):
            image(path, data, '设备播种样本', crop_hashes.get(path.stem[-24:], '设备作物样本'),
                  '按设备和页面保存的实际图标；设备记录 ' + path.stem[:8])
    for directory, kind in [('page_positions', '页面校准'), ('profile_regions', '资料识别区域'),
                             ('extreme_farm', '极限种植绑定')]:
        paths = ([data/directory/'profile.json'] if directory == 'extreme_farm'
                 else _files(data/directory, '*.json'))
        for path in paths:
            if not path.exists():
                continue
            record = _json(path, data)
            prefix = directory + '/' + path.name
            if record is None:
                result.append(Preview(prefix, kind, '无法读取 ' + path.stem[:8],
                                      '文件损坏、过大或不在允许目录内。\n' + str(path)))
                continue
            def geometry(suffix, title, shapes, note):
                result.append(Preview(prefix + ':' + suffix, kind, title,
                                      SCHEMATIC + '\n' + note + '\n' + str(path),
                                      shapes=tuple(shapes)))
            if directory == 'profile_regions':
                shapes = tuple((label, 'box', tuple(record[field]))
                               for field, label in [('id_box','ID'),('name_box','名称')]
                               if _numbers(record.get(field), (4,)))
                geometry('regions', '资料 ID / 名称框 ' + path.stem[:8], shapes,
                         '相对资料标题和 ID 标签的比例坐标；不代表原截图绝对位置。')
                continue
            if directory == 'extreme_farm':
                shapes = [('抽查点','point',tuple(record['probe']))] if _numbers(record.get('probe'),(2,)) else []
                geometry('probe','极限种植固定点',shapes,'归一化坐标 852×1920；独立手机绑定。')
                continue
            profiles = record.get('farm_outfit_profiles', [])
            if isinstance(profiles,list):
                for i,p in enumerate(profiles[:64]):
                    if isinstance(p,dict) and _numbers(p.get('board'),(4,)):
                        x,y,dx,dy = p['board']
                        shapes = [(str(r*4+c+1),'point',(x+dx*(c-r),y+dy*(c+r)))
                                  for r in range(6) for c in range(4)]
                        geometry('outfit:'+str(i),'花园装扮校准 %s / %s'%(path.stem[:8],i+1),shapes,
                                 '手动角点校准' if p.get('manual_corners') else '保存的地块网格校准')
                        appearance = p.get('appearance')
                        if isinstance(appearance,list) and len(appearance)==2:
                            for j,(encoded,size) in enumerate(zip(appearance,((38,20),(19,15)))):
                                try:
                                    if not isinstance(encoded,str) or len(encoded)>2048:
                                        continue
                                    pixels=base64.b64decode(encoded,validate=True)
                                    if len(pixels)!=size[0]*size[1]:
                                        continue
                                    result.append(Preview(prefix+':appearance:%s:%s'%(i,j),
                                        '花园装扮样本','装扮 %s 匹配片 %s / %s'%(i+1,j+1,path.stem[:8]),
                                        '实际保存的灰度缩略匹配图，不是完整截图。',
                                        pixels=pixels,pixel_size=size))
                                except ValueError:
                                    pass
            for key,value in list(record.items())[:256]:
                if key == 'farm_geometry' and _numbers(value,(8,)):
                    x,y,dx,dy,rx,ry,rw,rh=value
                    shapes=[(str(r*4+c+1),'point',(x+dx*(c-r),y+dy*(c+r))) for r in range(6) for c in range(4)]
                    if rw>0 and rh>0:
                        shapes.append(('底座锚点','box',(rx,ry,rx+rw,ry+rh)))
                    geometry(key,'花园自动定位缓存 '+path.stem[:8],shapes,'852×1920 归一化坐标')
                elif key == 'confirmed_board' and _numbers(value,(4,)):
                    x,y,dx,dy=value
                    shapes=[(str(r*4+c+1),'point',(x+dx*(c-r),y+dy*(c+r))) for r in range(6) for c in range(4)]
                    geometry(key,'花园已确认网格 '+path.stem[:8],shapes,'852×1920 归一化坐标')
                elif _numbers(value,(3,)) and value[2] in (0,1):
                    geometry(key,'单株预筛：'+key,[('预筛点','point',tuple(value[:2]))],
                             '相对底座偏移坐标；宽视野='+str(bool(value[2])))
                elif _numbers(value,(4,)) and value[0]<value[2] and value[1]<value[3]:
                    title = {'region':'好友采集识别范围','rim':'好友底座锚点','home':'好友回家锚点',
                             'tray':'作物栏范围'}.get(key, '页面区域：'+key)
                    geometry(key,title+' '+path.stem[:8],[(key,'box',tuple(value))],
                             '保存的页面坐标；好友范围采用630×1422，其他页面由各自识别坐标系定义。')
    used={str(item.path) for item in result if item.path is not None}
    for folder,pattern in [('assets','*.png'),('assets/farm','*.png'),
                            ('assets/friend','*.png'),('assets/orders','*.png')]:
        for path in _files(root/folder,pattern):
            if folder=='assets' and path.name not in ('clear_icon.png','search_icon.png','title_reference.png'):
                continue
            if str(path) not in used:
                image(path,root,'内置识别模板',path.stem,'程序内置匹配图；非本机框选。')
    return tuple(result[:MAX_ITEMS])


def _font():
    for path in ('C:/Windows/Fonts/msyh.ttc','C:/Windows/Fonts/simhei.ttf',
                 '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'):
        try:
            return ImageFont.truetype(path,18)
        except OSError:
            pass
    return ImageFont.load_default()


def render(item):
    """Open an actual saved image or draw explicitly non-photographic geometry."""
    if item.pixels and item.pixel_size:
        try:
            return Image.frombytes('L',item.pixel_size,item.pixels).convert('RGB')
        except (ValueError,TypeError):
            return None
    if item.path is not None:
        if not _safe(item.path,item.boundary,MAX_FILE):
            return None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', Image.DecompressionBombWarning)
                with Image.open(item.path) as source:
                    if source.width*source.height > 16_000_000:
                        return None
                    return source.convert('RGB').copy()
        except (OSError,ValueError,Image.DecompressionBombError,Image.DecompressionBombWarning):
            return None
    if not item.shapes:
        return None
    canvas=Image.new('RGB',(720,680),'#f3f6fa')
    draw=ImageDraw.Draw(canvas); font=_font()
    draw.text((20,16),SCHEMATIC,fill='#a53c20',font=font)
    draw.text((20,48),'仅展示已保存坐标的相对布局，不是手机截图',fill='#435269',font=font)
    points=[]
    for _,kind,values in item.shapes:
        points.extend([values[:2],values[2:]] if kind=='box' else [values])
    left=min(p[0] for p in points); top=min(p[1] for p in points)
    right=max(p[0] for p in points); bottom=max(p[1] for p in points)
    scale=min(600/max(right-left,1),480/max(bottom-top,1))
    def point(x,y): return (60+(x-left)*scale,120+(y-top)*scale)
    for label,kind,values in item.shapes:
        x,y=point(*values[:2])
        if kind=='box':
            r,b=point(*values[2:]);draw.rectangle((x,y,r,b),outline='#2876c7',width=3)
        else:
            draw.ellipse((x-5,y-5,x+5,y+5),fill='#2876c7')
        draw.text((x+6,y+6),str(label),fill='#243b53',font=font)
    canvas.info['description']=SCHEMATIC
    return canvas
