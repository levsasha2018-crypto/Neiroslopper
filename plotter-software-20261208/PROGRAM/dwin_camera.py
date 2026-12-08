"""Small colour camera snapshots for DGUS, independent of motion and Tk."""
from pathlib import Path
import queue
import threading

MAX_RECTS = 384
VIEW_WIDTH, VIEW_HEIGHT = 420, 278


def camera_rectangles(image, max_rects=MAX_RECTS):
    """Quantize and merge pixels into solid RGB565 rectangles, not outlines.

    The UART runs at 9600 baud: this is a still thumbnail. The laptop keeps
    the full-resolution photo. Every image is fully covered, including bars.
    """
    from PIL import Image
    from camera_vision import checked_image
    checked_image(image)
    if not 2 <= max_rects <= MAX_RECTS:
        raise ValueError('Некорректный размер миниатюры DWIN.')
    source=Image.fromarray(image[:, :, ::-1])
    aspect=source.width/source.height
    scale=min(VIEW_WIDTH/source.width,VIEW_HEIGHT/source.height)
    width=max(1,round(source.width*scale)); height=max(1,round(source.height*scale))
    left=(VIEW_WIDTH-width)//2; top=(VIEW_HEIGHT-height)//2
    base_x=max(1,min(64,round(42*aspect)))
    base_y=max(1,min(42,round(base_x/aspect)))
    sample=64
    while True:
        nx=max(1,round(base_x*sample/64))
        ny=max(1,round(base_y*sample/64))
        small=source.resize((nx,ny),Image.Resampling.LANCZOS)
        small=small.quantize(colors=16,method=Image.Quantize.FASTOCTREE).convert('RGB')
        pixels=small.load(); rectangles=[]; active={}
        for y in range(ny):
            next_active={}; x=0
            while x<nx:
                r,g,b=pixels[x,y]; colour=((r>>3)<<11)|((g>>2)<<5)|(b>>3)
                end=x+1
                while end<nx:
                    r,g,b=pixels[end,y]
                    if ((r>>3)<<11)|((g>>2)<<5)|(b>>3) != colour:break
                    end+=1
                key=(x,end,colour)
                if key in active:
                    index=active[key]; rectangles[index][3]=top+(y+1)*height//ny-1
                else:
                    index=len(rectangles)
                    rectangles.append([left+x*width//nx,top+y*height//ny,
                                       left+end*width//nx-1,top+(y+1)*height//ny-1,colour])
                next_active[key]=index; x=end
            active=next_active
        if len(rectangles)+1<=max_rects:
            return [(0,0,VIEW_WIDTH-1,VIEW_HEIGHT-1,0),*(tuple(r) for r in rectangles)]
        sample=max(1,int(sample*.8))


def capture_thumbnail(data_dir):
    from camera_client import discover_xiao, saved_xiao_address, xiao_endpoints, capture
    name, address = saved_xiao_address(Path(data_dir) / 'camera-connection.json')
    host, _ = discover_xiao(name, address)
    return camera_rectangles(capture(xiao_endpoints(host)[1]))


class PanelCamera:
    """One non-blocking snapshot; late results never cross a board session."""
    def __init__(self,publish,data_dir,*,capture_frame=None):
        self.publish=publish; self.data_dir=data_dir
        self.capture_frame=capture_frame or (lambda: capture_thumbnail(data_dir))
        self.results=queue.SimpleQueue(); self.active=None; self.worker=None; self.closed=False

    def start(self,request_id,session):
        if self.closed or self.worker is not None and self.worker.is_alive():return False
        token=object(); self.active=(token,request_id,session)
        def work():
            try: rectangles=self.capture_frame()
            except Exception: rectangles=None
            self.results.put((token,request_id,session,rectangles))
        self.worker=threading.Thread(target=work,name='DWIN-camera-snapshot',daemon=True)
        self.worker.start(); return True

    def pump(self,session):
        while True:
            try: token,request_id,expected,rectangles=self.results.get_nowait()
            except queue.Empty:break
            if not self.closed and self.active==(token,request_id,expected) and expected==session:
                self.active=None; self.publish(request_id,rectangles)

    def cancel(self):self.active=None
    def close(self):self.closed=True; self.cancel()
