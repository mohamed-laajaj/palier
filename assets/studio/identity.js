/* One profile for both the preview and p.page(theme="theme.css"). */
const Identity = (() => {
  const fonts = {
    geist:'Geist, system-ui, sans-serif',
    system:'system-ui, sans-serif',
    helvetica:'"Helvetica Neue", Helvetica, Arial, sans-serif',
    georgia:'Georgia, "Times New Roman", serif',
    local:'system-ui, sans-serif',
  };
  const corners = {square:[0,0],soft:[8,14],round:[18,24]};
  const spacing = {compact:3,standard:4,airy:5};
  const series={
    Default:['#2F60B2','#00786B','#BF5015','#6056B4','#48677E','#A04432','#28712D','#5F5A52'],
    Coast:['#005F80','#C45B17','#14876F','#4543A3','#B13B32','#4183B7','#286732','#495164'],
    Workshop:['#B13B32','#2861A6','#008170','#A35A00','#4D518F','#42712A','#1A789B','#58657A'],
  };
  const states={success:'#08743A',error:'#A64440',warning:'#965200',info:'#1967AB'};
  const initial = {name:'',color:'#2F60B2',font:'geist',face:'',radius:'soft',banner:'paper',density:'standard',logo:null};
  const examples = {
    cedar:{name:StudioText.text("Cedar"),color:'#00765B'},
    contrast:{name:'Contrast',color:'#064E67',font:'geist',radius:'soft',banner:'color'},
    orbit:{name:StudioText.text("Orbit"),color:'#6841CB',radius:'round',banner:'color'},
  };
  const white='#FFFFFF', black='#000000';
  function hex(value) {
    if (typeof value !== 'string') return null;
    const digits=value.trim().replace(/^#/,'');
    if (!/^(?:[\da-f]{3}|[\da-f]{6})$/i.test(digits)) return null;
    return '#'+(digits.length===3 ? digits.replace(/./g,c=>c+c) : digits).toUpperCase();
  }
  const channels = h => hex(h).slice(1).match(/../g).map(c=>parseInt(c,16));
  const color = rgb => '#'+rgb.map(c=>Math.round(c).toString(16).padStart(2,'0')).join('').toUpperCase();
  function luminance(h) {
    const [r,g,b]=channels(h).map(n=>n/255).map(c=>c<=.04045?c/12.92:((c+.055)/1.055)**2.4);
    return .2126*r+.7152*g+.0722*b;
  }
  function ratio(a,b) {
    const x=luminance(a), y=luminance(b);
    return (Math.max(x,y)+.05)/(Math.min(x,y)+.05);
  }
  function ink(background) {
    return ratio(black,background)>ratio(white,background) ? black : white;
  }
  function mix(a,b,t) {
    const end=channels(b);
    return color(channels(a).map((v,i)=>v+(end[i]-v)*t));
  }
  // Adjust only failing roles, never the logo or source color.
  function readable(value,paper,target) {
    if (ratio(value,paper)>=target) return value;
    const end=ink(paper);
    let lo=0, hi=1;
    for (let i=0;i<10;i++) {
      const t=(hi+lo)/2;
      if (ratio(mix(value,end,t),paper)>=target) hi=t;
      else lo=t;
    }
    return mix(value,end,hi);
  }

  function palette(profile, dark) {
    const {color:brand,logo,banner,font,radius}=profile;
    const [small,large]=corners[radius];
    const theme=dark
      ? {paper:'#121A28',ink:'#F2F5FB',dim:'#A7B5CA',line:'#344054',faint:'#1B2638',control:'#73849C'}
      : {paper:white,ink:'#151E30',dim:'#58657A',line:'#DFE4EC',faint:'#F4F7FB',control:'#808DA0'};
    const header=banner==='color'?brand:banner==='black'?black:theme.paper;
    const text=readable(brand,theme.paper,5.6);
    const chart=readable(brand,theme.paper,dark?5:4.5);
    const fg=ink(brand);
    const matte=logo && logo.transparent && ratio(logo.foreground,header)<2.7
      ? (ink(logo.foreground)===black?'#101010':white) : 'transparent';
    const roles={};
    if (profile.series) profile.series.forEach((v,i)=>{roles['series-'+(i+1)]=readable(v,theme.paper,4.6)});
    if (profile.states) for (const key of Object.keys(states)) roles[key]=readable(profile.states[key],theme.paper,5.6);
    return {...theme,brand,text,chart,fg,header,matte,roles,
      headerText:banner==='paper'?theme.ink:ink(header),
      outline:ratio(brand,theme.paper)<3?text:brand,
      hover:mix(brand,fg===white?black:white,.1),
      soft:readable(mix(text,theme.paper,.29),theme.faint,3.05),
      family:font==='local' && profile.face ? quoted(profile.face)+', '+fonts.local : fonts[font],
      radius:small+'px',outer:large+'px',unit:spacing[profile.density ?? 'standard'],
    };
  }

  // Treat user input as CSS string data, never rules.
  const quoted = name => '"'+Array.from(name,c=>'\\'+c.codePointAt(0).toString(16)+' ').join('')+'"';
  const logoWidth = logo => Math.max(12,Math.min(150,Math.round(30*logo.width/logo.height)));
  function tokens(p) {
    const accentInk=ink(p.text);
    return {
      ...p.roles,
      'bg':p.paper,'surface':p.paper,'surface-elevated':p.paper,
      'text':p.ink,'text-muted':p.dim,'border':p.line,'border-strong':p.control,
      'accent':p.text,'accent-hover':mix(p.text,accentInk===black?white:black,.09),
      'on-accent':accentInk,
      'table-head-bg':p.faint,'ground':p.faint,'header-bg':p.header,'header-text':p.headerText,
      'space':p.unit+'px',
      'sidebar-bg':p.faint,'sidebar-surface':p.paper,'sidebar-text':p.ink,'sidebar-border':p.line,
      'font-sans':p.family,'radius':p.radius,'radius-card':p.outer,'radius-button':p.radius,
    };
  }
  const declarations = props=>Object.entries(props).map(([k,v])=>`  --pal-${k}: ${v};`).join('\n');

  function stylesheet(profile) {
    const {name,color,font,radius,banner,logo,density}=profile;
    const meta={name,color,font,face:font==='local'?profile.face:'',radius,banner,density,logo:!!logo,
      series:profile.series,states:profile.states,numbers:profile.numbers};
    const light=palette(profile,false), dark=palette(profile,true);
    const base=tokens(light);
    const changes=Object.fromEntries(Object.entries(tokens(dark)).filter(([k,v])=>base[k]!==v));
    function block(p,values) {
      return `${declarations(values)}
  --ligne-chart: ${p.chart};
  --ligne-matte: ${p.matte};
  --ligne-outline: ${p.outline};`;
    }
    const darkVars=block(dark,changes);
    // Palier ajoute lui-même la couche palier.theme, en session comme à l'export.
    const rules=[`/* Palier-Ligne/1 ${encodeURIComponent(JSON.stringify(meta))} */
/* In palier.toml under [ui]: theme = "theme.css"
   For one page: p.page(theme="theme.css") */
:root {
${block(light,base)}
  --ligne-brand: ${light.brand};
  --ligne-on-brand: ${light.fg};
  --ligne-hover: ${light.hover};${profile.numbers && profile.numbers!=='auto'?'\n  --ligne-numbers: '+profile.numbers+';':''}
  --logo: var(--pal-accent);
}
:root[data-theme="dark"] {
${darkVars}
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
${darkVars.replace(/^/gm,'  ')}
  }
}
/* Use the brand for single series, leaving categorical palettes distinct. */
.chart .s0 { --c: var(--ligne-chart); }
.pal-grid .metric { border-radius: var(--pal-radius-card); }
.pal-btn.primary, .button.primary {
  background: var(--ligne-brand);
  color: var(--ligne-on-brand);
  border-color: var(--ligne-outline);
}
.pal-btn.primary:hover, .button.primary:hover {
  background: var(--ligne-hover);
  color: var(--ligne-on-brand);
  border-color: var(--ligne-outline);
}
.pal-header {
  border-top: 3px solid var(--ligne-brand);
  border-bottom: 1px solid var(--pal-border);
}
.pal-header .tool:focus-visible { outline-color: var(--pal-header-text); }
.pal-header #run, .pal-header #activity, .pal-header .tool { color: var(--pal-header-text); }
.pal-header #run::before { background: var(--pal-header-text); }`];
    if (name || logo) {
      rules.push(`.pal-header #brand { display: none; }
.pal-header { justify-content: flex-start; gap: 10px; }
.pal-header #state { order: 2; margin-left: auto; }
@media (max-width: 600px) {
  .pal-header { flex-wrap: wrap; }
  .pal-header::after { max-width: ${logo?'calc(100% - min(28vw, '+logoWidth(logo)+'px) - 12px)':'100%'}; }
}`);
      if (logo) rules.push(`.pal-header::before {
  content: "";
  flex: 0 0 min(28vw, ${logoWidth(logo)}px);
  height: 30px;
  background: var(--ligne-matte) url("${logo.src}") center / contain no-repeat;
  box-shadow: 0 0 0 3px var(--ligne-matte);
}`);
      if (name) rules.push(`.pal-header::after {
  content: ${quoted(name)};
  min-width: 0;
  overflow-wrap: anywhere;
  font: 650 18px/1.2 var(--pal-font-sans);
  letter-spacing: -.025em;
}`);
    } else rules.push('.pal-header #brand .water { stroke: var(--pal-header-text); }');
    return rules.join('\n')+'\n';
  }

  // Parse only the versioned manifest and optional PNG. Regenerate the stylesheet
  // from a validated profile; never execute imported rules.
  function parse(source) {
    const invalid=new Error(StudioText.text("Choose a theme.css file downloaded from this editor."));
    const header=/^\/\* Palier-Ligne\/1 (\S{1,4096}) \*\//.exec(source);
    if (!header) throw invalid;
    let data;
    try { data=JSON.parse(decodeURIComponent(header[1])) } catch { throw invalid }
    if (!data || typeof data.name!=='string' || data.name.length>64 ||
      (data.face!==undefined && (typeof data.face!=='string' || data.face.length>64)) ||
      !hex(data.color) || typeof data.font!=='string' || !Object.hasOwn(fonts,data.font) ||
      typeof data.radius!=='string' || !Object.hasOwn(corners,data.radius) ||
      (data.density!==undefined && (typeof data.density!=='string' || !Object.hasOwn(spacing,data.density))) ||
      !['paper','color','black'].includes(data.banner) || typeof data.logo!=='boolean') throw invalid;
    const png=data.logo ? /url\("(data:image\/png;base64,[\w+/]+=*)"\)/.exec(source)?.[1] : null;
    if (data.logo && !png) throw invalid;
    const extra={};
    if (data.numbers!==undefined) {
      if (!['auto','fr-FR','en-US'].includes(data.numbers)) throw invalid;
      extra.numbers=data.numbers;
    }
    if (data.series!==undefined) {
      if (!Array.isArray(data.series) || data.series.length!==8 || !data.series.every(hex)) throw invalid;
      extra.series=data.series.map(hex);
    }
    if (data.states!==undefined) {
      extra.states={};
      for (const key of Object.keys(states)) {
        const color=hex(data.states?.[key]);
        if (!color) throw invalid;
        extra.states[key]=color;
      }
    }
    return {...extra,name:data.name.replace(/[\x00-\x1f]/g,'').trim(),color:hex(data.color),font:data.font,
      face:(data.face || '').trim(),radius:data.radius,banner:data.banner,density:data.density ?? 'standard',logo:png};
  }
  return {initial,examples,fonts,series,states,hex,color,channels,ratio,ink,palette,stylesheet,parse,logoWidth};
})();
