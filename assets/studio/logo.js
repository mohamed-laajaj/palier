/* Files stay in this browser. Decode SVG as an image, not DOM nodes.
   Keep only a header-sized PNG. */
const Logo = (() => {
  function raster(w,h) {
    const canvas=document.createElement('canvas');
    canvas.width=w;
    canvas.height=h;
    return canvas.getContext('2d',{willReadFrequently:true});
  }
  function analyze(ctx) {
    const {width,height}=ctx.canvas;
    const pixels=ctx.getImageData(0,0,width,height).data;
    const bins=new Map();
    let opacity=0;
    for (let i=0;i<pixels.length;i+=4) {
      const alpha=pixels[i+3];
      opacity+=alpha/255;
      if (alpha<100) continue;
      const r=pixels[i], g=pixels[i+1], b=pixels[i+2];
      const key=(r>>4)*256+(g>>4)*16+(b>>4);
      let bin=bins.get(key);
      if (!bin) {
        bin={count:0,rgb:[0,0,0]};
        bins.set(key,bin);
      }
      bin.count+=alpha;
      bin.rgb[0]+=r*alpha;
      bin.rgb[1]+=g*alpha;
      bin.rgb[2]+=b*alpha;
    }
    if (!bins.size) throw new Error(StudioText.text("The logo is transparent. Choose a visible image."));
    const buckets=[...bins.values()].map(({count,rgb})=>{
      const mean=rgb.map(v=>Math.round(v/count));
      const chroma=Math.max(...mean)-Math.min(...mean);
      return {mean,count,chroma,hex:Identity.color(mean)};
    });
    const main=buckets.reduce((a,b)=>a.count>b.count?a:b);
    // Ignore white margins and anti-aliasing when sampling colors.
    // Above a channel difference of 96, prioritize coverage:
    // a small vivid highlight should not outrank a larger flat area.
    const score=b=>b.count*(Math.min(96,b.chroma)+30);
    const colors=[];
    for (const b of buckets.sort((a,b)=>score(b)-score(a))) {
      if (b.chroma<22 || b.count < opacity*255*.001) continue;
      if (colors.some(other=>Math.hypot(...other.mean.map((c,i)=>c-b.mean[i]))<56)) continue;
      colors.push(b);
      if (colors.length>=6) break;
    }
    return {
      src:ctx.canvas.toDataURL('image/png'),width,height,foreground:main.hex,
      transparent:opacity<width*height*.97,colors:colors.map(b=>b.hex),
    };
  }
  async function read(file) {
    const local=typeof file!=='string';
    if (local) {
      if (file.size>10*1024*1024) throw new Error(StudioText.text("Choose a logo smaller than 10 MB."));
      if (file.type && !/^image\/(png|jpeg|webp|svg\+xml)$/.test(file.type)) {
        throw new Error(StudioText.text("Use a PNG, SVG, JPG or WebP logo."));
      }
    } else if (!file.startsWith('data:image/png;base64,')) throw new Error(StudioText.text("Invalid logo."));
    const url=local?URL.createObjectURL(file):file;
    const image=new Image();
    try {
      image.src=url;
      await image.decode();
      const w=image.naturalWidth,h=image.naturalHeight;
      if (!w || !h) throw new Error();
      const scale=Math.min(600/w,144/h,file.type==='image/svg+xml'?Infinity:1);
      const canvas=raster(Math.max(1,Math.round(scale*w)),Math.max(1,Math.round(scale*h)));
      canvas.drawImage(image,0,0,canvas.canvas.width,canvas.canvas.height);
      return analyze(canvas);
    } catch (error) {
      if (error.message === StudioText.text("The logo is transparent. Choose a visible image.")) throw error;
      throw new Error(StudioText.text("Cannot read this logo. Try another image or a PNG."));
    } finally {
      if (local) URL.revokeObjectURL(url);
    }
  }

  // Deux signes de démonstration originaux ; pas de logo officiel fourni par le labo.
  function example(key) {
    if (key==='contrast') return null;
    const ctx=raster(96,96);
    if (key==='cedar') {
      ctx.fillStyle=Identity.examples.cedar.color;
      for (let i=0;i<3;i++) {
        const y=5+23*i, x=31+i*6;
        ctx.beginPath();
        ctx.moveTo(48,y);
        ctx.lineTo(48+x,y+32);
        ctx.lineTo(48-x,y+32);
        ctx.closePath();
        ctx.fill();
      }
      ctx.fillRect(42,82,12,10);
    } else {
      ctx.strokeStyle='#ffffff';
      ctx.lineWidth=7;
      for (let i=0;i<3;i++) {
        ctx.beginPath();
        ctx.ellipse(48,48,42,18,i*Math.PI/3,0,2*Math.PI);
        ctx.stroke();
      }
    }
    return analyze(ctx);
  }
  return {read,example};
})();
