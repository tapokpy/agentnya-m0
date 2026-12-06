#!/usr/bin/env python3
"""Собирает страницу «Навыки» v2.0 из data/skills-catalog.json.

Каталог — единственный источник данных: правим JSON, пересобираем страницу.
Запуск: python3 build_skills.py
Пишет skills.html и его копию skills-v2.html (прежний адрес из навигации).
"""
import html
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
CAT = json.load(open(os.path.join(HERE, "data", "skills-catalog.json"), encoding="utf-8"))


def e(s):
    return html.escape(str(s), quote=True)


CSS = """
.p-wrap{max-width:var(--wrap,1240px);margin:0 auto;padding:0 24px}
.bhead{display:flex;align-items:center;gap:9px;margin:0 0 10px}
.bnum{color:var(--dim);font:600 12px/1 inherit;letter-spacing:.08em}
.blabel{color:var(--dim);font-size:11.5px;letter-spacing:.08em;text-transform:uppercase;font-weight:600}
h2.bt{font-size:clamp(21px,2.4vw,27px);line-height:1.2;letter-spacing:-.02em;margin:0 0 8px;font-weight:600}
.bsub{color:var(--dim);margin:0 0 18px;max-width:64ch;font-size:16px}
section.blk{padding:44px 0;border-top:1px solid var(--line)}
section.blk:first-of-type{border-top:0}

/* 01 hero + чат */
.p-hero{padding:20px 0 6px}
.p-hero h1{font-size:clamp(26px,3.6vw,38px);line-height:1.12;letter-spacing:-.03em;margin:6px 0 16px;font-weight:600;text-align:center}
.ask{display:flex;align-items:center;gap:8px;max-width:720px;margin:0 auto;padding:7px 7px 7px 18px;
  background:#fff;border:1px solid var(--border,#D2D2D7);border-radius:18px;box-shadow:var(--shadow)}
.ask:focus-within{border-color:var(--acc);box-shadow:0 0 0 4px rgba(0,113,227,.12)}
.ask input{flex:1;min-width:0;border:0;outline:0;background:transparent;font:inherit;font-size:16px;padding:8px 0;color:var(--txt)}
.ask input::placeholder{color:var(--dim)}
.ask button{flex:0 0 auto;width:38px;height:38px;border:0;border-radius:11px;background:var(--acc);color:#fff;cursor:pointer;
  display:inline-flex;align-items:center;justify-content:center;transition:background .18s}
.ask button:hover{background:var(--acc2)}
.ask button:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.askex{display:flex;flex-wrap:wrap;gap:6px 14px;justify-content:center;margin:12px auto 0;max-width:760px;color:var(--dim);font-size:13.5px}
.askex button{background:none;border:0;padding:0;color:var(--dim);font:inherit;font-size:13.5px;cursor:pointer;border-bottom:1px dashed var(--line2)}
.askex button:hover{color:var(--acc);border-color:var(--acc)}

/* 02 три шага */
.p-how{padding:26px 0 30px}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:6px}
.step{position:relative;background:var(--bg2);border-radius:14px;padding:14px 15px}
.step i{display:inline-flex;align-items:center;justify-content:center;width:26px;height:26px;color:var(--acc);align-items:center;justify-content:center;border-radius:8px;background:#fff;
  box-shadow:0 1px 3px rgba(0,0,0,.06);margin-bottom:8px;font-style:normal;font-size:14px}
.step b{display:block;font-size:15px;margin-bottom:3px}
.step span{color:var(--dim);font-size:13.5px;line-height:1.4}

/* 03 google — компактный макет в один экран */
.g8{display:none}
.gw{display:flex;gap:14px;align-items:flex-start;background:var(--card);border:1px solid var(--line);
  border-radius:16px;padding:13px 15px}
.gw>i{font-style:normal;display:inline-flex;width:32px;height:32px;flex:0 0 auto}
.gwb{flex:1 1 auto;min-width:0}
.gwtop{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.gwtop b{font-size:15.5px}
.gw p{margin:3px 0 0;font-size:13.5px;color:var(--dim);line-height:1.35}
.gwfoot{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-top:5px;font-size:12.5px;color:#5f5f66}
.g3sec{padding:30px 0}
.gwfoot details summary{cursor:pointer;color:var(--link);font-size:12.5px;background:none;border:0;
  padding:0;margin:0;border-radius:0;font-weight:500}
.gwfoot details summary::-webkit-details-marker{display:none}
.gwfoot details summary::before{content:none}
.gwfoot details p{margin:6px 0 0;font-size:12.5px;line-height:1.45;color:var(--dim)}
.plat{display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.g4{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:12px}
.g4 .gc{border-radius:14px;padding:11px 13px;gap:0}
.g4 .gc .gctop{display:flex;align-items:center;gap:7px;margin-bottom:5px}
.g4 .gc i{font-style:normal;display:inline-flex;width:20px;height:20px;flex:0 0 auto}
.g4 .gc b{font-size:13.8px;line-height:1.25;display:block;font-weight:600}
.g4 .gc p{margin:3px 0 0;font-size:12.3px;color:var(--dim);line-height:1.35}
.gcbot{display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-top:7px}
.prio{font-size:10px;padding:1px 6px;border-radius:999px;background:#f1f1f4;color:#5f5f66;white-space:nowrap}
.prio.must{background:#e7f0fe;color:#0b57d0;font-weight:600}
.prio.want{background:#fdf1e3;color:#9a5b12}
.gdev{font-size:10px;padding:1px 6px;border-radius:999px;background:#f1f1f4;color:#5f5f66;white-space:nowrap}
.gopt{display:grid;grid-template-columns:auto repeat(4,minmax(0,1fr));align-items:baseline;
  gap:4px 14px;margin-top:12px;padding:9px 14px;background:var(--bg2);border-radius:14px}
.gopt .lab{font-size:11px;color:#5f5f66;white-space:nowrap}
.gopt .gi2{display:flex;align-items:flex-start;gap:5px;font-size:12px;color:#3a3a3c;min-width:0}
.gwt{min-width:0}
.gopt .gi2 b,.gopt .gi2 em{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gopt .gi2 i{font-style:normal;display:inline-flex;width:14px;height:14px;align-self:center}
.gopt .gi2 b{font-weight:600;line-height:1.3}
.gopt .gi2 em{font-style:normal;color:#5f5f66;font-size:11px;white-space:nowrap}
.gtail{margin:9px 0 0;font-size:11.5px;color:#5f5f66}
.gone{display:flex;justify-content:center;margin-top:11px}
.gone .btn{display:inline-flex;align-items:center;gap:8px}
.gone .btn svg{flex:0 0 auto}

/* 04.7 заказные навыки, 04.8 автоматизации */
.b4{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.a15{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.styles3{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-top:14px}
.stc{display:flex;flex-direction:column;background:#fff;border:1px solid var(--border);border-radius:16px;padding:16px 16px 14px}
.stc-h{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.stc-h .sn{color:#5f5f66;font-size:12px;font-weight:600;letter-spacing:.06em}
.stc-i{display:inline-flex;width:30px;height:30px;border-radius:9px;align-items:center;justify-content:center;background:var(--surface-blue,#EAF1FC);color:var(--link);flex:0 0 auto}
.stc-h b{font-size:15.5px;line-height:1.25;color:var(--txt)}
.stc p{margin:0 0 10px;font-size:12.8px;line-height:1.45;color:#5f5f66}
.stpv{margin:0 0 12px;font-size:12.4px;border:0;background:none;padding:0}
.stc .stpv summary{cursor:pointer;color:var(--link);font-size:12.6px;font-weight:500;background:none;border:0;
  border-radius:0;padding:6px 0;margin:0;min-height:44px;display:flex;align-items:center;gap:6px}
.stc .stpv summary::before{content:'+';font-weight:600}
.stc .stpv[open] summary::before{content:'−'}
.stc .stpv summary::-webkit-details-marker{display:none}
.stc .stpv p{margin:8px 0 0;font-size:12.4px;line-height:1.45;color:#1d1d1f;background:var(--bg2,#F5F5F7);border-radius:10px;padding:10px 12px}
.stc-b{margin-top:auto;min-height:40px;width:100%}
.ownstyle{display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap;margin-top:16px;padding:14px;border:1px solid var(--border);border-radius:16px;background:var(--bg2,#F5F5F7)}
.osf{flex:1 1 320px;display:flex;flex-direction:column;gap:6px;min-width:0}
.osf span{font-size:12px;font-weight:600;letter-spacing:.04em;color:#5f5f66;text-transform:uppercase}
.osf input{min-height:44px;border:1px solid var(--border);border-radius:11px;background:#fff;padding:0 12px;font:inherit;font-size:14px;color:var(--txt);min-width:0;width:100%}
.bhint{margin:6px 0 0;font-size:13px;color:#5f5f66}

@media(max-width:1180px){.b4{grid-template-columns:repeat(2,1fr)}.a15{grid-template-columns:repeat(2,1fr)}}
@media(max-width:700px){.b4,.a15{grid-template-columns:1fr}}
.rq,.ac{display:flex;flex-direction:column;background:var(--card);border:1px solid var(--line);border-radius:14px;
  padding:13px 14px;transition:border-color .18s,box-shadow .18s}
.rq.on,.ac.on{border-color:#0b57d0;box-shadow:0 0 0 2px rgba(11,87,208,.12)}
.rq .rqh,.ac .ach{display:flex;align-items:center;gap:8px;margin-bottom:7px}
.rq .sn,.ac .sn{font-size:11.5px;font-weight:600;color:#5f5f66}
.rq .q,.ac .q{font-size:9.5px;padding:2px 7px;border-radius:999px;background:#fdf3e2;color:#8a5a00;font-weight:600;margin-left:auto;white-space:nowrap}
.ro{font-size:9.5px;padding:2px 7px;border-radius:999px;background:#f1f1f4;color:#5f5f66;font-weight:600;margin-left:auto;white-space:nowrap}
.rq > b,.ac > b{font-size:13.5px;line-height:1.25;margin-bottom:5px}
.rq p,.ac p{margin:0 0 8px;font-size:11.8px;color:var(--dim);line-height:1.38}
.rq em,.ac em{font-style:normal;font-size:11px;color:#5f5f66;line-height:1.35;padding-top:7px;
  border-top:1px dashed var(--line);margin:auto 0 9px}
.pick{margin-top:auto;font:inherit;font-size:12px;font-weight:600;color:#0b57d0;background:#eef4fe;
  border:1px solid #d3e2fb;border-radius:9px;padding:7px 10px;cursor:pointer;
  display:flex;align-items:center;justify-content:center;gap:6px}
.pick::before{content:"+";font-weight:700}
.rq.on .pick,.ac.on .pick{background:#0b57d0;border-color:#0b57d0;color:#fff}
.rq.on .pick::before,.ac.on .pick::before{content:"\2713"}
.reqbar{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:14px 0 4px}
.reqbar .btn{display:inline-flex;align-items:center;gap:8px}
.reqbar .btn[disabled]{opacity:.45;cursor:not-allowed}
.reqbar > span{font-size:11.5px;color:#5f5f66;flex:1 1 260px}
.shead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin:26px 0 4px}
.shead h3{margin:0;font-size:19px;letter-spacing:-.01em}
.shead .tagq{font-size:10.5px;padding:2px 8px;border-radius:999px;background:#f1f1f4;color:#5f5f66;font-weight:600}
.shead + p{margin:0 0 12px;font-size:12.6px;color:var(--dim)}
.p8 .pc:first-child{position:relative}
.p8 .pc:first-child::after{content:"Рекомендуем";position:absolute;top:10px;right:10px;font-size:9.5px;
  padding:2px 7px;border-radius:999px;background:#e7f0fe;color:#0b57d0;font-weight:600}

/* 04 базовые */
.b2{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.fcard{display:flex;flex-direction:column;background:var(--card);border:1px solid var(--line);
  border-radius:16px;padding:17px 18px 15px}
.fhead{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.fhl{display:flex;align-items:center;gap:7px;min-width:0}
.fhead .gdev2{margin-left:auto;flex:0 0 auto;white-space:nowrap}
.fhead .sn{font-size:12px;color:#5f5f66;font-weight:600}
.fbadge{font-size:10px;padding:2px 8px;border-radius:999px;background:#e7f0fe;color:#0b57d0;font-weight:600}
.fbadge.prem{background:#f3ecfd;color:#6a33c4}
.fbadge.super{background:#fdf3e2;color:#8a5a00}
.fdev2{font-size:10.5px;padding:2px 9px;border-radius:999px;background:#f1f1f4;color:#5f5f66;margin-left:auto}
.fcard h3{margin:0 0 6px;font-size:17px;line-height:1.22;letter-spacing:-.01em}
.fcard > p{margin:0 0 9px;font-size:12.8px;color:var(--dim);line-height:1.42}
.flist{list-style:none;margin:0 0 11px;padding:0;display:grid;gap:5px}
.flist li{position:relative;padding-left:16px;font-size:12.4px;line-height:1.38;color:#3a3a3c}
.flist li::before{content:"";position:absolute;left:2px;top:6px;width:7px;height:7px;border-radius:50%;
  background:#0b57d0;opacity:.5}
.fex{margin:auto 0 10px;padding:9px 11px;background:var(--bg2);border-radius:11px}
.fex span{display:block;font-size:10.5px;letter-spacing:.04em;text-transform:uppercase;color:#5f5f66;margin-bottom:3px}
.fex q{font-size:12.4px;color:#1d1d1f;line-height:1.38;quotes:'«' '»'}
.fcta{display:inline-flex;align-items:center;justify-content:center;gap:8px;width:100%;
  padding:10px 12px;border-radius:12px;border:1px solid var(--line);background:#fff;
  font:inherit;font-size:12.6px;font-weight:600;color:#0b57d0;cursor:pointer;transition:.16s}
.fcta:hover{background:#f5f8ff;border-color:#c8dbfb}
.fcta svg{flex:0 0 auto}
.fnote{margin:8px 0 0;font-size:11.5px;color:#5f5f66}


.b6{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
.bc{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px;display:flex;flex-direction:column}
.bc .top{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.bc .top i{font-style:normal;display:inline-flex;color:var(--acc)}
.bc b{font-size:15.5px;line-height:1.25}
.bc p{margin:0 0 10px;color:var(--dim);font-size:13.5px;line-height:1.45}
.bc .exq2{margin-top:auto;font-size:13px;color:#3a3a3c;background:var(--bg2);border-radius:10px;padding:8px 10px}
.bc .req{font-size:11.5px;color:#5f5f66;margin-top:8px}

/* 05 пресеты */
.p8{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.pc{background:var(--bg2);border-radius:14px;padding:13px}
.pc b{display:block;font-size:14px;margin-bottom:4px}
.pc p{margin:0;color:var(--dim);font-size:12.5px;line-height:1.4}

/* 06 фильтры + 07 сценарии */
.tools{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:12px}
.search{flex:1 1 260px;display:flex;align-items:center;gap:8px;background:#fff;border:1px solid var(--line2);border-radius:12px;padding:9px 12px}
.search input{flex:1;min-width:0;border:0;outline:0;background:none;font:inherit;font-size:15px}
.search:focus-within{border-color:var(--acc)}
.chips{display:flex;flex-wrap:wrap;gap:7px}
.chip2{border:1px solid var(--line2);background:#fff;color:#3a3a3c;border-radius:999px;padding:6px 12px;font:inherit;font-size:12.5px;cursor:pointer}
.chip2[aria-pressed="true"]{background:var(--txt);border-color:var(--txt);color:#fff}
.chip2:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.count{color:var(--dim);font-size:12.5px;margin:10px 0 0}
.s30{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:14px}
.sc{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;display:flex;flex-direction:column}
.sc[hidden]{display:none}
.sc .head{display:flex;align-items:center;gap:7px;margin-bottom:6px}
.sc .sn{font:600 10.5px/1 ui-monospace,Menlo,monospace;color:#5f5f66}
.sc b{font-size:14.5px;line-height:1.25}
.sc p{margin:6px 0 8px;color:var(--dim);font-size:13px;line-height:1.45}
.sc .ex{font-size:12.5px;background:var(--bg2);border-radius:9px;padding:7px 9px;color:#3a3a3c;margin-bottom:8px}
.sc .meta{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:auto}
.tag{font-size:11px;color:var(--dim);background:var(--bg2);border-radius:999px;padding:2px 7px}
.st{font-size:11px;border-radius:999px;padding:2px 7px;background:#e9f7ee;color:var(--ok)}
.st.need{background:#fff3e6;color:var(--warn)} .st.dev{background:#f1f2f5;color:#6b6b73}
.cp{margin-top:10px;border:1px solid var(--line2);background:#fff;border-radius:10px;padding:8px 10px;font:inherit;font-size:12.5px;color:var(--acc);cursor:pointer;width:100%}
.cp:hover{border-color:var(--acc);background:#f7fbff}
.cp:focus-visible{outline:2px solid var(--acc);outline-offset:1px}
.empty{display:none;padding:22px;text-align:center;color:var(--dim);background:var(--bg2);border-radius:14px;margin-top:14px}
.empty.on{display:block}

/* 08-09 */
.two{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.box{background:var(--bg2);border-radius:16px;padding:18px}
.box p{margin:0 0 12px;color:#3a3a3c;font-size:14.5px;line-height:1.5}
.box .example{background:#fff;border-radius:12px;padding:12px 14px;font-size:13.5px;color:#3a3a3c;margin-bottom:12px}

/* 10 faq */
.faq details{border-top:1px solid var(--line);padding:14px 0}
.faq details:last-child{border-bottom:1px solid var(--line)}
.faq summary{cursor:pointer;font-size:15.5px;font-weight:500}
.faq p{margin:8px 0 0;color:var(--dim);font-size:14px;line-height:1.55;max-width:74ch}

/* чат */
.chat{position:fixed;right:22px;bottom:22px;width:410px;max-width:calc(100vw - 24px);height:min(560px,calc(100vh - 32px));
  background:#fff;border:1px solid var(--line2);border-radius:18px;box-shadow:var(--shadow2);display:none;flex-direction:column;z-index:60;overflow:hidden}
.chat.on{display:flex}
.chat-h{display:flex;align-items:center;justify-content:space-between;padding:12px 14px;border-bottom:1px solid var(--line);font-size:14px;font-weight:600}
.chat-h button{border:0;background:none;font-size:20px;line-height:1;color:var(--dim);cursor:pointer;padding:0 4px}
.chat-log{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:10px}
.m{max-width:92%;padding:9px 12px;border-radius:12px;font-size:13.5px;line-height:1.45}
.m.bot{background:var(--bg2);color:var(--txt);align-self:flex-start}
.m.me{background:var(--acc);color:#fff;align-self:flex-end}
.m .r{border-top:1px solid rgba(0,0,0,.07);margin:8px 0 6px}
.m .rc{display:block;width:100%;text-align:left;background:#fff;border:1px solid var(--line2);border-radius:9px;padding:7px 9px;margin-top:6px;font:inherit;font-size:12.5px;cursor:pointer;color:var(--txt)}
.m .rc:hover{border-color:var(--acc)}
.m .rc b{display:block;font-size:13px}
.m .rc span{color:var(--dim);font-size:12px}
.chat-f{display:flex;gap:8px;padding:10px;border-top:1px solid var(--line)}
.chat-f input{flex:1;min-width:0;border:1px solid var(--line2);border-radius:10px;padding:9px 11px;font:inherit;font-size:14px;outline:0}
.chat-f input:focus{border-color:var(--acc)}
.chat-f button{border:0;border-radius:10px;background:var(--acc);color:#fff;width:40px;font-size:16px;cursor:pointer}
.chat-f button[disabled]{opacity:.5;cursor:default}
.chat-note{font-size:11.5px;color:#5f5f66;padding:0 14px 10px}

/* toast */
.toast{position:fixed;left:50%;bottom:26px;transform:translate(-50%,14px);background:#1d1d1f;color:#fff;font-size:13.5px;
  padding:11px 16px;border-radius:12px;box-shadow:var(--shadow2);opacity:0;pointer-events:none;transition:.2s;z-index:80;max-width:calc(100vw - 40px);text-align:center}
.toast.on{opacity:1;transform:translate(-50%,0)}
.fallback{display:none;margin-top:8px}
.fallback.on{display:block}
.fallback textarea{width:100%;min-height:74px;border:1px solid var(--line2);border-radius:10px;padding:9px;font:inherit;font-size:13px;resize:vertical}

.exqline{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.exqline button{font:inherit;font-size:13px;color:#0b57d0;background:#f2f6fd;border:1px solid #dbe6f7;
  border-radius:999px;padding:7px 13px;cursor:pointer;transition:background .18s,border-color .18s}
.exqline button:hover{background:#e8f0fd;border-color:#c7dbf7}

/* 04.8: группы, PPAI TECH, запасное поле копирования */
.shead.sub{margin-top:20px}
.shead.sub h3{font-size:16px}
.pt{font-size:12px;letter-spacing:.06em}
.q.tech{background:#e8f2ff;color:#0a4fa0;letter-spacing:.04em}
.pick.copy::before{content:""}
.ptline{background:#eef5ff;border-radius:8px;padding:6px 8px;font-size:11.4px;color:#0a3f7a;margin:0 0 8px}
.cfb{display:none;position:fixed;left:50%;bottom:18px;transform:translateX(-50%);width:min(680px,92vw);background:#fff;border:1px solid var(--line);border-radius:14px;box-shadow:0 14px 40px rgba(16,24,40,.18);padding:10px 12px;z-index:95}
.cfb.on{display:block}
.cfbh{display:flex;justify-content:space-between;gap:8px;font-size:11px;color:#5f5f66;margin-bottom:6px}
.cfbx{border:0;background:none;font-size:18px;line-height:1;color:#5f5f66;cursor:pointer}
.cfb textarea{width:100%;height:96px;border:1px solid var(--line);border-radius:8px;padding:8px;font:12px/1.45 ui-monospace,Menlo,monospace;resize:vertical}
  padding:0;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink)}

footer.pf{border-top:1px solid var(--line);padding:26px 0 34px;color:var(--dim);font-size:13px}
footer.pf .wrap{display:flex;flex-wrap:wrap;gap:8px 18px;justify-content:space-between}
footer.pf a{color:var(--dim)}

@media (max-width:1000px){
  .g8{grid-template-columns:repeat(2,1fr)}
  .g4{grid-template-columns:repeat(2,1fr)}
  .p8{grid-template-columns:repeat(2,1fr)}
  .s30{grid-template-columns:repeat(2,1fr)}
  .b6{grid-template-columns:repeat(2,1fr)}
}
@media (max-width:1180px){
  .b2{grid-template-columns:repeat(2,1fr)}
}
@media (max-width:1000px){
  .styles3{grid-template-columns:repeat(2,1fr)}
  /* MOB: планшет — читаемые кегли вместо мелких 11.5–11.8 */
  .rq p,.ac p{font-size:12.4px}
  .gtail,.fnote,.chat-note,.bc .req,.reqbar > span,.rq .sn,.ac .sn{font-size:12px}
  .blabel{font-size:12px}
}
@media (max-width:700px){
  .styles3{grid-template-columns:1fr}
  .ownstyle{align-items:stretch}.ownstyle .btn{width:100%}
  /* MOB: компактная шапка, читаемые кегли, тап-таргеты */
  header nav a:nth-child(1),header nav a:nth-child(4){display:none}
  .p-hero .ask input{font-size:16px}
  .rq p,.ac p{font-size:12.5px}
  .rq em,.ac em{font-size:11.6px}
  .rq .q,.ro{font-size:10.8px}
  .prio,.gdev,.fbadge{font-size:10.8px}
  .gtail,.fnote,.bc .req,.chat-note{font-size:12px}
  .tag,.st{font-size:11.6px}
  .rq button,.ac button,.cp{min-height:40px}
  .steps{grid-template-columns:1fr}
  .g8,.g4,.p8,.s30,.b6,.b2,.two{grid-template-columns:1fr}
  .gw{flex-wrap:wrap}
  .gopt{display:block;padding:10px 12px}
  .gopt .gi2{margin-top:5px}
  .gopt .gi2{display:flex;margin-top:4px}
  section.blk{padding:34px 0}
  .chat{right:0;bottom:0;width:100%;height:88vh;border-radius:16px 16px 0 0}
  .p-hero h1{font-size:26px}
}
"""

JS = r"""
(function(){
  /* MOB: короткий плейсхолдер, чтобы не обрезался на телефоне */
  (function(){
    var inp = document.getElementById('askInput');
    if(!inp) return;
    var full = inp.getAttribute('placeholder')||'';
    var mq = window.matchMedia('(max-width:560px)');
    function apply(){ inp.placeholder = mq.matches ? 'Спросите агента…' : full; }
    apply(); mq.addEventListener && mq.addEventListener('change', apply);
  })();
  var data = JSON.parse(document.getElementById('cat').textContent);
  var byId = {}; data.scenarios.forEach(function(s){ byId[s.id]=s; });
  var toastEl = document.getElementById('toast');
  var tmr;
  function toast(msg){ toastEl.textContent = msg; toastEl.classList.add('on');
    clearTimeout(tmr); tmr = setTimeout(function(){ toastEl.classList.remove('on'); }, 3200); }

  /* копирование с запасным вариантом, если буфер недоступен */
  function copy(text, btn){
    function fallback(){
      var box = document.getElementById('cfb');
      if(!box){
        box = document.createElement('div'); box.id = 'cfb'; box.className = 'cfb';
        box.innerHTML = '<div class="cfbh"><span>Скопируйте вручную: выделите текст и нажмите Ctrl+C</span>'
          + '<button type="button" class="cfbx" aria-label="Закрыть">×</button></div>';
        var t = document.createElement('textarea'); t.readOnly = true; box.appendChild(t);
        document.body.appendChild(box);
        box.querySelector('.cfbx').addEventListener('click', function(){ box.classList.remove('on'); });
      }
      var ta = box.querySelector('textarea'); ta.value = text;
      box.classList.add('on'); ta.focus(); ta.select();
    }
    var hint = btn.parentNode.querySelector('[data-aftercopy]');
    if(hint){ hint.textContent = hint.getAttribute('data-aftercopy'); }
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(function(){
        toast((btn && btn.getAttribute('data-toast')) || 'Инструкция скопирована. Откройте своего агента в Telegram и отправьте её сообщением');
      }).catch(fallback);
    } else { fallback(); }
  }
  /* блок 11: свой стиль — собираем запрос из поля, пустое не копируем */
  var ownBtn = document.getElementById('copyOwn');
  if(ownBtn){ ownBtn.addEventListener('click', function(){
    var inp = document.getElementById('ownStyle');
    var v = (inp && inp.value || '').trim();
    if(!v){ toast('Сначала опишите стиль — одной-двух фраз достаточно'); if(inp) inp.focus(); return; }
    copy('Запомни мои предпочтения по стилю общения: ' + v, ownBtn);
  }); }
  document.addEventListener('click', function(ev){
    var b = ev.target.closest('[data-copy]');
    if(!b) return;
    copy(b.getAttribute('data-copy'), b);
  });

  /* 04.7 и 04.8: выбор карточек и сборка заявки */
  var pickState = {};
  function picked(prefix){
    return Array.prototype.slice.call(document.querySelectorAll('[data-pick]'))
      .filter(function(b){ return pickState[b.getAttribute('data-pick')]; })
      .filter(function(b){ return b.getAttribute('data-pick').indexOf(prefix) === 0; })
      .map(function(b){ return b.parentNode.querySelector('b').textContent
        + ' (' + b.getAttribute('data-pick') + ')'; });
  }
  function refreshReq(){
    var by = picked('04'), au = picked('A');
    var b1 = document.getElementById('copyByReq'), n1 = document.getElementById('byReqNote');
    var b2 = document.getElementById('copyAuto'),  n2 = document.getElementById('autoNote');
    if(b1){
      b1.disabled = by.length === 0;
      b1.textContent = by.length ? 'Скопировать заявку · ' + by.length : 'Скопировать заявку';
      b1.setAttribute('data-copy', 'Мне интересны навыки Агентни: ' + by.join(', ')
        + '. Адаптируйте их под мои рабочие задачи и сообщите, что нужно для запуска: данные, доступы и сроки.');
      n1.textContent = by.length
        ? 'Выбрано ' + by.length + ' из 4. Заявка собирается из названий, ваши данные в неё не попадают.'
        : 'Ничего не выбрано. Отметьте карточки — заявка соберётся из их названий.';
    }
    if(b2){
      b2.disabled = au.length === 0;
      b2.textContent = au.length ? 'Скопировать заявку · ' + au.length : 'Скопировать заявку';
      b2.setAttribute('data-copy', 'Мне интересны автоматизации отдела продаж: ' + au.join(', ')
        + '. Расскажите, как запустить их в режиме чтения на тестовой воронке до включения в работу.');
      n2.textContent = au.length ? 'Выбрано ' + au.length + ' из 5.'
        : 'Пять заказных сценариев: A03, A07, A11, A12, A13.';
    }
  }
  document.addEventListener('click', function(ev){
    var p = ev.target.closest('[data-pick]');
    if(!p) return;
    var id = p.getAttribute('data-pick');
    pickState[id] = !pickState[id];
    p.setAttribute('aria-pressed', pickState[id] ? 'true' : 'false');
    var card = p.closest('.rq, .ac');
    if(card){ card.classList.toggle('on', !!pickState[id]); }
    refreshReq();
  });
  refreshReq();


  /* чат: окно, приветствие, подбор по каталогу */
  var chat = document.getElementById('chatPanel');
  var log = document.getElementById('chatLog');
  var input = document.getElementById('chatInput');
  var sendBtn = document.getElementById('chatSend');
  var asked = false, pending = false, lastQuery = '', prevQuery = '';

  function openChat(){
    chat.classList.add('on'); chat.setAttribute('aria-hidden','false');
    if(!asked){
      asked = true;
      addBot('Привет! Расскажите, чем вы занимаетесь или какую задачу хотите решить. Я помогу подобрать возможности Агентни.');
    }
    setTimeout(function(){ input.focus(); }, 60);
  }
  function addMe(text){
    var d = document.createElement('div'); d.className = 'm me'; d.textContent = text;
    log.appendChild(d); log.scrollTop = log.scrollHeight;
  }
  function addBot(text, cards){
    var d = document.createElement('div'); d.className = 'm bot';
    d.textContent = text;
    if(cards && cards.length){
      var hr = document.createElement('div'); hr.className = 'r'; d.appendChild(hr);
      cards.forEach(function(s){
        var b = document.createElement('button'); b.className = 'rc'; b.type = 'button';
        b.setAttribute('data-copy', s.copy_text);
        b.innerHTML = '<b></b><span></span>';
        b.querySelector('b').textContent = s.num + ' · ' + s.title;
        b.querySelector('span').textContent = s.summary
          + (s.status === 'in_dev' ? ' · в разработке' : (s.status === 'need' ? ' · нужно подключение' : ''));
        d.appendChild(b);
      });
    }
    log.appendChild(d); log.scrollTop = log.scrollHeight;
    return d;
  }

  var STOP = ('и в во не на я что как чем мне меня мой моя для с со по а но или это этот эта у '
    + 'может можешь помочь поможет агент агента умеет делать сделать подбери подобрать хочу нужно '
    + 'какой какие есть ли интересно занимаюсь занимаетесь занимается работа работе сам сама мне '
    + 'мы вы он она они ты я ну да нет тоже ещё еще вообще просто').split(/\s+/);
  var END = ['иями','ями','ами','ией','иях','ях','ах','ов','ев','ей','ий','ый','ой','ая','яя','ое','ее',
    'ые','ие','ом','ем','ую','юю','ия','ью','ам','ям','ть','ся','а','я','о','е','у','ю','ы','и','ь'];
  function norm(s){ return s.toLowerCase().replace(/ё/g,'е').replace(/[^а-яa-z0-9\s]/g,' ').split(/\s+/).filter(Boolean); }
  function stem(w){
    for(var i=0;i<END.length;i++){
      var suf = END[i];
      if(w.length - suf.length >= 4 && w.slice(-suf.length) === suf) return w.slice(0, -suf.length);
    }
    return w;
  }
  var ALIAS = {
    'менеджер':['кп','клиент','продаж'],
    'продаж':['кп','клиент','продаж'],
    'руковод':['итог','повестк','сводк'],
    'директор':['итог','повестк','сводк'],
    'фриланс':['смет','срок','кп'],
    'заказчик':['кп','смет','срок'],
    'студент':['конспект','объяснен','учеб'],
    'учеб':['конспект','объяснен','самопроверк'],
    'экзамен':['конспект','объяснен','план'],
    'родител':['семь','покупк','напомин'],
    'ребенок':['семь','покупк','напомин'],
    'семь':['покупк','напомин','врач'],
    'инженер':['расчет','документ','цен'],
    'бухгалтер':['расход','таблиц','бюджет'],
    'путешеств':['поездк','маршрут','билет'],
    'поездк':['поездк','маршрут'],
    'встреч':['встреч','расписан','событ','повестк'],
    'календар':['расписан','событ','встреч'],
    'письм':['письм','почт','входящ','черновик'],
    'почт':['почт','письм','входящ'],
    'отчет':['итог','сводк','таблиц'],
    'звонок':['клиент','напомин'],
    'срок':['срок','напомин'],
    'дедлайн':['срок','напомин'],
    'голос':['голос','расшифровк'],
    'файл':['файл','pdf','документ'],
    'перевод':['перевод','язык'],
    'тренировк':['тренировк','спорт','упражнен'],
    'покупк':['покупк','продукт','еда'],
    'бюджет':['бюджет','расход','эконом'],
    'деньг':['бюджет','расход','эконом'],
    'код':['код','ошибк'],
    'контент':['контент','публикац','идеи'],
    'поиск':['поиск','источник'],
    'найти':['поиск','источник'],
    'команд':['повестк','итог','дел'],
    'поставщик':['цен','товар','письм']
  };
  function expand(words){
    var out = words.slice();
    words.forEach(function(w){
      (ALIAS[w] || []).forEach(function(x){ if(out.indexOf(x) < 0) out.push(x); });
    });
    return out;
  }
  function fieldMap(s){
    var f = {};
    function put(list, w){ list.forEach(function(x){ if(x.length < 2) return; var k = stem(x); f[k] = Math.max(f[k] || 0, w); }); }
    put(norm(s.title), 3);
    put(norm(s.tags.join(' ')), 3);
    put(norm(s.category_title), 2);
    put(norm(s.summary), 1);
    return f;
  }
  function buildIndex(list){ return list.map(function(s){ return {s: s, f: fieldMap(s)}; }); }
  var INDEX = buildIndex(data.scenarios.filter(function(s){ return s.status !== 'in_dev'; }));
  var INDEX_DEV = buildIndex(data.scenarios.filter(function(s){ return s.status === 'in_dev'; }));
  var GENERAL = ['S01', 'S15', 'S05'];
  function byId2(id){
    return data.scenarios.filter(function(s){ return s.id === id && s.status !== 'in_dev'; })[0];
  }
  function scoreOn(index, q){
    var words = norm(q).filter(function(w){ return w.length > 2 && STOP.indexOf(w) < 0; }).map(stem);
    if(!words.length){ return []; }
    var terms = expand(words);
    return index.map(function(x){
      var v = 0;
      terms.forEach(function(w){ if(x.f[w]) v += x.f[w] * (words.indexOf(w) >= 0 ? 1 : 0.7); });
      return {s: x.s, v: v};
    }).filter(function(x){ return x.v > 0; })
      .sort(function(a,b){ return b.v - a.v || a.s.num.localeCompare(b.s.num); });
  }

  function pick(q){
    var words = norm(q).filter(function(w){ return w.length > 2 && STOP.indexOf(w) < 0; }).map(stem);
    if(!words.length || (words.length === 1 && words[0] === 'навык')){
      return GENERAL.map(byId2).filter(Boolean);
    }
    var scored = scoreOn(INDEX, q);
    var top = scored.slice(0,3);
    if(top.length && top.length < 3){
      var t0 = top[0].s;
      var rel = data.scenarios.filter(function(s){
        return s.status !== 'in_dev' && s.id !== t0.id
          && !top.some(function(t){ return t.s.id === s.id; });
      }).map(function(s){
        var share = s.tags.filter(function(t){ return t0.tags.indexOf(t) >= 0; }).length;
        return {s: s, share: share, same: s.category === t0.category ? 1 : 0};
      }).filter(function(x){ return x.share > 0 || (x.same && t0.category !== 'rest'); })
        .sort(function(a,b){ return b.share - a.share || b.same - a.same || a.s.num.localeCompare(b.s.num); });
      rel.forEach(function(x){ if(top.length < 3) top.push(x); });
    }
    return top.map(function(x){ return x.s; });
  }

  /* --- ответы про подключение: настройка, синхронизация, доступы --- */
  var DISTINCT = ['андроид','android','айфон','iphone','gmail','диск','drive','отключ','отозв','не вижу','что у меня сегодня'];
  function kbAnswer(q){
    var s = q.toLowerCase().replace(/ё/g,'е');
    var best = null, bestScore = 0, bestDistinct = false;
    (data.integrations || []).forEach(function(item){
      var sc = 0, dis = false;
      item.keys.forEach(function(k){
        var kk = k.toLowerCase().replace(/ё/g,'е');
        if(s.indexOf(kk) >= 0){ sc++; if(DISTINCT.indexOf(kk) >= 0) dis = true; }
      });
      if(sc > bestScore || (sc === bestScore && dis && !bestDistinct)){
        best = item; bestScore = sc; bestDistinct = dis;
      }
    });
    if(!best) return null;
    if(bestScore >= 2 || (bestScore === 1 && bestDistinct)) return best;
    return null;
  }

  /* сценарий есть в каталоге, но ещё проверяется */
  function pickDev(q){ return scoreOn(INDEX_DEV, q).slice(0,1).map(function(x){ return x.s; }); }

  function answer(q){
    if(pending) return;
    lastQuery = q; pending = true; sendBtn.disabled = true;
    addMe(q);
    var wait = document.createElement('div'); wait.className = 'm bot'; wait.textContent = 'Смотрю каталог…';
    log.appendChild(wait); log.scrollTop = log.scrollHeight;
    setTimeout(function(){
      try {
        var kb = kbAnswer(q);
        if(kb){
          prevQuery = q; wait.remove();
          addBot(kb.answer);
          if(kb.link){
            var lk = document.createElement('a');
            lk.href = kb.link.u; lk.target = '_blank'; lk.rel = 'noopener';
            lk.className = 'rc'; lk.textContent = kb.link.t;
            lk.style.display = 'block'; lk.style.textDecoration = 'none';
            log.lastChild.appendChild(lk);
          }
        } else {
        var found = pick(q);
        if(prevQuery && /^(а|и|ещё|еще|тогда|про)\b/i.test(q.trim())){   /* уточняющий вопрос */
          var seen = {};
          found.forEach(function(x){ seen[x.num] = 1; });
          pick(prevQuery + ' ' + q).forEach(function(x){
            if(found.length < 3 && !seen[x.num]){ found.push(x); seen[x.num] = 1; }
          });
        }
        prevQuery = q;
        wait.remove();
        if(found.length){
          addBot('Похоже, вам подойдёт. Скопируйте запрос кнопкой и отправьте своему агенту в Telegram:', found);
        } else {
          var dev = pickDev(q);
          if(dev.length){
            addBot('Такой сценарий в каталоге есть, но он ещё в разработке — мы его проверяем. '
              + 'Запрос можно сохранить и попробовать позже:', dev);
          } else {
            var d = addBot('Точного совпадения в каталоге нет. Посмотрите все 30 сценариев ниже или спросите иначе — например, «письма», «встречи», «документы».');
            var a = document.createElement('a'); a.href = '#block-07-scenarios'; a.className = 'rc'; a.textContent = 'Перейти к каталогу сценариев';
            a.style.display = 'block'; a.style.textDecoration = 'none';
            d.appendChild(a);
          }
        }
        }
      } catch(err){
        wait.remove();
        var d2 = addBot('Не получилось подобрать ответ. Попробуйте ещё раз.');
        var r = document.createElement('button'); r.className = 'rc'; r.type = 'button'; r.textContent = 'Повторить запрос';
        r.onclick = function(){ r.remove(); answer(lastQuery); };
        d2.appendChild(r);
      }
      pending = false; sendBtn.disabled = false;
    }, 420);
  }

  /* 08-10 перенесены в чат: подсказки первого экрана */
  function chip(d, text, fn){
    var b = document.createElement('button'); b.type = 'button'; b.className = 'rc'; b.textContent = text;
    b.onclick = function(){ b.remove(); fn(); }; d.appendChild(b); return b;
  }
  function copyChip(d, text, payload){
    var b = document.createElement('button'); b.type = 'button'; b.className = 'rc';
    b.textContent = text; b.setAttribute('data-copy', payload); d.appendChild(b);
  }
  function quickFaq(){
    var d = addBot('Девять частых вопросов. Нажмите любой — отвечу коротко.');
    (data.faq || []).forEach(function(f){
      var b = document.createElement('button'); b.type = 'button'; b.className = 'rc'; b.textContent = f.q;
      b.onclick = function(){ b.remove(); addMe(f.q); addBot(f.a); };
      d.appendChild(b);
    });
  }
  function quickSkill(){
    var d = addBot('Опишите агенту повторяющуюся задачу словами: что приходит, что сделать и в каком виде '
      + 'вернуть результат. Он уточнит шаги, покажет пример и включит регулярный запуск только после вашего согласия.');
    copyChip(d, 'Скопировать запрос', 'Запомни, как я прошу делать эту задачу: {{опишите шаги}}. Сохрани как личный навык '
      + 'и применяй, когда я скажу «сделай как обычно». Если чего-то не хватает — уточни, не угадывай.');
  }
  function quickIdea(){
    var d = addBot('Расскажите, какой навык нужен. Агент соберёт заявку и передаст её на проверку: навык появится '
      + 'в каталоге только после того, как мы убедимся, что он действительно работает.');
    copyChip(d, 'Скопировать запрос', 'Предложи новый навык для каталога Агентни: {{что нужно делать и зачем}}. '
      + 'Опиши, какие данные нужны, что агент вернёт и какие ограничения учесть.');
  }
  var QUICK = {faq: quickFaq, skill: quickSkill, idea: quickIdea};
  Array.prototype.forEach.call(document.querySelectorAll('[data-quick]'), function(b){
    b.addEventListener('click', function(){
      openChat();
      var f = QUICK[b.getAttribute('data-quick')]; if(f) f();
      var inp = document.getElementById('askInput'); if(inp) inp.focus();
    });
  });
  var HASH = {'#block-08-custom':'skill', '#block-09-suggest':'idea', '#block-10-faq':'faq'};
  if(HASH[location.hash]){
    var hb = document.querySelector('[data-quick="' + HASH[location.hash] + '"]');
    if(hb) setTimeout(function(){ hb.click(); }, 250);
  }

  document.getElementById('askForm').addEventListener('submit', function(ev){
    ev.preventDefault();
    var v = document.getElementById('askInput').value.trim();
    openChat();
    if(v) answer(v);
    this.reset();
  });
  document.getElementById('askInput').addEventListener('keydown', function(ev){
    if(ev.key === 'Enter'){ ev.preventDefault(); document.getElementById('askForm').dispatchEvent(new Event('submit')); }
  });
  Array.prototype.forEach.call(document.querySelectorAll('.exq'), function(b){
    b.addEventListener('click', function(){ openChat(); answer(b.textContent.trim()); });
  });
  sendBtn.addEventListener('click', function(){
    var v = input.value.trim(); if(!v) return; input.value = ''; answer(v);
  });
  input.addEventListener('keydown', function(ev){
    if(ev.key === 'Enter'){ ev.preventDefault(); sendBtn.click(); }
  });
  document.getElementById('chatClose').addEventListener('click', function(){
    chat.classList.remove('on'); chat.setAttribute('aria-hidden','true');
  });
  document.addEventListener('keydown', function(ev){
    if(ev.key === 'Escape' && chat.classList.contains('on')){
      chat.classList.remove('on'); chat.setAttribute('aria-hidden','true');
    }
  });

  /* поиск и фильтр по категориям: прячем карточки, номера остаются */
  var q = document.getElementById('q');
  var chips = document.querySelectorAll('.chip2');
  var cards = document.querySelectorAll('.sc');
  var empty = document.getElementById('empty');
  var count = document.getElementById('count');
  var active = '';
  function apply(){
    var term = norm(q.value).map(stem);
    var shown = 0;
    Array.prototype.forEach.call(cards, function(c){
      var okCat = !active || c.getAttribute('data-cat') === active;
      var hay = norm(c.getAttribute('data-search')).map(stem).join(' ');
      var okTerm = !term.length || term.every(function(w){ return hay.indexOf(w) >= 0; });
      var ok = okCat && okTerm;
      c.hidden = !ok; if(ok) shown++;
    });
    empty.classList.toggle('on', shown === 0);
    count.textContent = 'Показано ' + shown + ' из ' + cards.length + ' сценариев';
  }
  if(q){
    q.addEventListener('input', apply);
    Array.prototype.forEach.call(chips, function(ch){
      ch.addEventListener('click', function(){
        active = ch.getAttribute('aria-pressed') === 'true' ? '' : ch.getAttribute('data-cat');
        Array.prototype.forEach.call(chips, function(o){ o.setAttribute('aria-pressed', o.getAttribute('data-cat') === active ? 'true' : 'false'); });
        apply();
      });
    });
    var reset = document.getElementById('reset');
    if(reset) reset.addEventListener('click', function(){
      q.value = ''; active = '';
      Array.prototype.forEach.call(chips, function(o){ o.setAttribute('aria-pressed','false'); });
      apply(); q.focus();
    });
    apply();
  }
})();
"""

def svg(paths, w=18):
    return ('<svg width="%d" height="%d" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">%s</svg>'
            % (w, w, paths))


ICONS = {
    "calendar": svg('<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M8 3v4M16 3v4M3 10h18"/>'),
    "mail": svg('<rect x="3" y="5" width="18" height="14" rx="3"/><path d="m3.5 7 8.5 6 8.5-6"/>'),
    "drive": svg('<path d="M4 7h6l2 2h8v10H4z"/>'),
    "docs": svg('<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4M10 12h6M10 16h6"/>'),
    "sheets": svg('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M9 10v10M15 10v10"/>'),
    "tasks": svg('<rect x="3" y="4" width="18" height="16" rx="3"/><path d="m7 12 3 3 6-6"/>'),
    "contacts": svg('<circle cx="12" cy="9" r="3.4"/><path d="M5 20c1.4-3.4 4-5 7-5s5.6 1.6 7 5"/>'),
    "photos": svg('<rect x="3" y="5" width="18" height="14" rx="3"/><circle cx="9" cy="10" r="1.6"/><path d="m4 18 5-4 4 3 3-2 4 3"/>'),
    "chat": svg('<path d="M4 5h16v11H9l-5 4z"/>'),
    "mic": svg('<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>'),
    "search": svg('<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/>'),
    "puzzle": svg('<path d="M9 4a2 2 0 1 1 4 0v2h3a1 1 0 0 1 1 1v3h-2a2 2 0 1 0 0 4h2v3a1 1 0 0 1-1 1h-3v-2a2 2 0 1 0-4 0v2H6a1 1 0 0 1-1-1v-3h2a2 2 0 1 0 0-4H5V7a1 1 0 0 1 1-1h3z"/>'),
    "check": svg('<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>'),
}
GICONS = {
    "gcal": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><rect x="3" y="4.5" width="18" height="16.5" rx="2.6" fill="#fff" stroke="#4285F4" stroke-width="1.7"/><path d="M3 9.2h18" stroke="#4285F4" stroke-width="1.7"/><path d="M7.6 6.4v2.2M16.4 6.4v2.2" stroke="#4285F4" stroke-width="1.7" stroke-linecap="round"/><rect x="7.2" y="12" width="9.6" height="6" rx="1.2" fill="#4285F4"/></svg>',
    "gmail": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><path d="M3 7.4 12 14l9-6.6V18a1.6 1.6 0 0 1-1.6 1.6H4.6A1.6 1.6 0 0 1 3 18z" fill="#fff" stroke="#EA4335" stroke-width="1.7" stroke-linejoin="round"/><path d="m3 7.4 9 6.6 9-6.6" fill="none" stroke="#EA4335" stroke-width="1.7" stroke-linejoin="round"/></svg>',
    "gdrive": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><path d="M9.6 4h4.8l6.4 11h-4.8z" fill="#FBBC04"/><path d="M9.6 4 3.2 15l2.4 4.2L12 8.2z" fill="#34A853"/><path d="M3.2 15h13.6l-2.4 4.2H5.6z" fill="#4285F4"/></svg>',
    "gdocs": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><rect x="5" y="3" width="14" height="18" rx="2" fill="#fff" stroke="#4285F4" stroke-width="1.6"/><path d="M8.6 9h6.8M8.6 12.4h6.8M8.6 15.8h4.4" stroke="#4285F4" stroke-width="1.5" stroke-linecap="round"/></svg>',
    "gsheets": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><rect x="5" y="3" width="14" height="18" rx="2" fill="#fff" stroke="#0F9D58" stroke-width="1.6"/><path d="M8.4 9h7.2M8.4 13h7.2M8.4 17h7.2M12 9v8" stroke="#0F9D58" stroke-width="1.3"/></svg>',
    "gcontacts": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><circle cx="12" cy="12" r="9" fill="#fff" stroke="#4285F4" stroke-width="1.6"/><circle cx="12" cy="9.8" r="2.5" fill="#4285F4"/><path d="M6.9 18c1.2-2.3 3-3.5 5.1-3.5s3.9 1.2 5.1 3.5" fill="#4285F4"/></svg>',
    "gtasks": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><circle cx="12" cy="12" r="9" fill="#fff" stroke="#4285F4" stroke-width="1.6"/><path d="m8 12 2.6 2.6L16 9.4" fill="none" stroke="#4285F4" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    "gslides": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2.4" fill="#fff" stroke="#F4B400" stroke-width="1.6"/><rect x="8" y="8.6" width="8" height="6.8" rx="1" fill="#F4B400"/></svg>',
    "gphotos": '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><circle cx="12" cy="7.6" r="4.2" fill="#4285F4"/><circle cx="16.4" cy="12" r="4.2" fill="#EA4335" opacity=".92"/><circle cx="12" cy="16.4" r="4.2" fill="#FBBC04" opacity=".92"/><circle cx="7.6" cy="12" r="4.2" fill="#0F9D58" opacity=".92"/></svg>',
    "globe": svg('<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.6 2.5 15.4 0 18M12 3c-2.5 2.6-2.5 15.4 0 18"/>'),
}

ICON = {
    "calendar": ICONS["calendar"], "mail": ICONS["mail"], "drive": ICONS["drive"], "docs": ICONS["docs"],
    "sheets": ICONS["sheets"], "tasks": ICONS["tasks"], "contacts": ICONS["contacts"], "photos": ICONS["photos"],
    "calendar-plan": ICONS["calendar"], "mail-draft": ICONS["mail"], "telegram-digest": ICONS["chat"],
    "docs-digest": ICONS["docs"], "voice-notes": ICONS["mic"], "search-check": ICONS["search"],
}
STEP_ICON = [ICONS["puzzle"], ICONS["chat"], ICONS["check"]]


GOOGLE_CTA = ("Помоги мне подключить Google-аккаунт: календарь, почту и диск. "
              "Объясни возможности и предложи необходимые разрешения")


def google_status_text(st):
    return "В разработке" if st == "checking" else "Проверено"


def google_status(st):
    return f'<span class="gdev">{google_status_text(st)}</span>'


def google_cards():
    g = {x["num"]: x for x in CAT["google"]}
    cal = g["03.1"]
    wide = (
        '<article class="gw">'
        f'<i>{GICONS.get(cal["slug"], "")}</i>'
        '<div class="gwb">'
        f'<div class="gwtop"><span class="gn">{e(cal["num"])}</span><b>{e(cal["title"])}</b>'
        f'<span class="prio {cal["prio_class"]}">{e(cal["prio"])}</span>'
        f'<span class="gdev">{google_status_text(cal["status"])}</span></div>'
        f'<p>{e(cal["summary"])}</p>'
        '<div class="gwfoot"><span class="plat">iPhone · Android · Компьютер</span>'
        '<details><summary>Как включить синхронизацию</summary>'
        '<p>iPhone: Настройки → Приложения → Календарь → Учётные записи Календаря → Добавить учётную запись → Google, '
        'затем включите «Календари». Android: Настройки → Пароли и учётные записи → Добавить аккаунт → Google, '
        'затем в Google Календаре включите синхронизацию. Локальные и iCloud-события не синхронизируются '
        'автоматически, мгновенное обновление не гарантируется.</p></details></div>'
        '</div></article>'
    )
    main = "\n".join(
        '<article class="gc">'
        f'<div class="gctop"><i>{GICONS.get(x["slug"], "")}</i><span class="gn">{e(x["num"])}</span></div>'
        f'<b>{e(x["title"])}</b><p>{e(x["summary"])}</p>'
        f'<div class="gcbot"><span class="prio {x["prio_class"]}">{e(x["prio"])}</span>'
        f'<span class="gdev">{google_status_text(x["status"])}</span></div>'
        '</article>'
        for x in CAT["google"] if x["num"] in ("03.2", "03.3", "03.4", "03.5")
    )
    opt = "".join(
        f'<span class="gi2"><i>{GICONS.get(x["slug"], "")}</i><span class="gwt">'
        f'<b>{e(x["num"])} {e(x["title"].replace("Google ", ""))}</b>'
        f'<em>{e(x["summary"].rstrip("."))}</em></span></span>'
        for x in CAT["google"] if x["num"] in ("03.6", "03.7", "03.8", "03.9")
    )
    return ("  " + wide + '\n    <div class="g4">\n' + main + '\n    </div>\n'
            '    <div class="gopt"><span class="lab">Необязательно</span>' + opt + '</div>')


def basic_cards():
    out = []
    for b in CAT["basics"]:
        bl = b["badge"].lower()
        prem = " prem" if bl == "premium" else (" super" if bl == "super premium" else "")
        items = "".join(f"<li>{e(x)}</li>" for x in b["bullets"])
        out.append(
            '<article class="fcard">'
            f'<div class="fhead"><span class="fhl"><span class="sn">{e(b["num"])}</span>'
            f'<span class="fbadge{prem}">{e(b["badge"])}</span></span>'
            f'<span class="gdev2">{google_status_text(b.get("status", "checking"))}</span></div>'
            f'<h3>{e(b["title"])}</h3>'
            f'<p>{e(b["summary"])}</p>'
            f'<ul class="flist">{items}</ul>'
            f'<div class="fex"><span>Пример запроса</span><q>{e(b["example"])}</q></div>'
            f'<button class="fcta" data-copy="{e(b["copy_text"])}">'
            '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<rect x="9" y="9" width="11" height="11" rx="2.4"/><path d="M15 5.5H6a2 2 0 0 0-2 2V16"/></svg>'
            f'{e(b["cta"])}</button>'
            '</article>'
        )
    return "\n".join(out)


def by_request_cards():
    by_id = {a["id"]: a for a in CAT["automations"]}
    out = []
    for x in CAT["by_request"]:
        pid = x.get("prompt_id")
        if pid and pid in by_id:
            btn = (f'<button class="pick copy" type="button" data-copy="{e(by_id[pid]["prompt"])}">'
                   'Скопировать промпт</button>')
        else:
            btn = (f'<button class="pick" type="button" data-pick="{e(x["id"])}" aria-pressed="false">'
                   'Мне интересно</button>')
        out.append(
            f'<article class="rq" data-card="{e(x["id"])}">'
            f'<div class="rqh"><span class="sn">{e(x["num"])}</span>'
            '<span class="q">В разработке — по заявке</span></div>'
            f'<b>{e(x["title"])}</b><p>{e(x["summary"])}</p><em>{e(x["note"])}</em>{btn}'
            '</article>'
        )
    return "\n".join(out)


def _auto_card(a):
    if a["kind"] == "ready":
        tag = ('<span class="q">Готовый промпт</span>' if not a.get("tech")
               else '<span class="q tech">PPAI TECH</span>')
        cta = (f'<button class="pick copy" type="button" data-copy="{e(a["prompt"])}">'
               'Скопировать промпт</button>')
    else:
        tag = '<span class="ro">В разработке · по заявке</span>'
        cta = (f'<button class="pick" type="button" data-pick="{e(a["id"])}" aria-pressed="false">'
               'Мне интересно</button>')
    title = e(a["title"])
    if a.get("tech"):
        title = title.replace("PPAI Tech", '<strong class="pt">PPAI TECH</strong>')
    techline = ('<p class="ptline">Через <strong class="pt">PPAI TECH</strong> — '
                'технические данные, подбор и расчёт только оттуда.</p>') if a.get("tech") else ""
    return (f'<article class="ac" data-card="{e(a["id"])}">'
            f'<div class="ach"><span class="sn">{e(a["id"])}</span>{tag}</div>'
            f'<b>{title}</b>'
            f'<p>Запуск: {e(a["trigger"])}</p>{techline}'
            f'<em>{e(a["result"])}</em>{cta}</article>')


def automation_cards(kind):
    return "\n".join(_auto_card(a) for a in CAT["automations"] if a["kind"] == kind)


# ===== Блок 11: стили общения (ТЗ W13, 06.12.2026) =====
STYLES = [
    ("11.1", "Дружелюбный",
     "Тёплое, естественное общение. Поддержка и понятные ответы без лишней официальности.",
     "Настрой мой постоянный стиль общения: отвечай дружелюбно, естественно и уважительно. Объясняй понятно, используй немного уместных эмодзи. Избегай лишних вступлений и повторов.",
     '<circle cx="12" cy="12" r="9"/><path d="M8.5 14.5c1 1.2 2.2 1.8 3.5 1.8s2.5-.6 3.5-1.8"/><path d="M9 9.5h.01M15 9.5h.01"/>'),
    ("11.2", "Деловой",
     "Профессионально и по делу: результат, решение, следующий шаг. Подходит для работы и переговоров.",
     "Настрой мой постоянный стиль общения: отвечай профессионально, по делу, без лишних вступлений. Сначала результат, затем необходимые факты, решение и следующий шаг.",
     '<rect x="3" y="7.5" width="18" height="12" rx="2.5"/><path d="M9 7.5V6a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v1.5"/><path d="M3 12.5h18"/>'),
    ("11.3", "Краткий",
     "Минимум слов, максимум пользы. Только важная информация и необходимые действия.",
     "Настрой мои постоянные предпочтения: отвечай кратко, без повторов и необязательных вступлений. Простые вопросы закрывай одной фразой, сложные объясняй настолько подробно, насколько необходимо для точности и безопасности.",
     '<path d="M13 3 6 13h5l-1 8 8-11h-5l1-7Z"/>'),
    ("11.4", "Наставник",
     "Объясняет сложное простыми словами, помогает разобраться и освоить новое.",
     "Настрой мой постоянный стиль общения: объясняй как наставник, простыми словами и по шагам. Приводи понятные примеры, если они полезны. Учитывай мой уровень знаний, не говори свысока.",
     '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H19v16H6.5A2.5 2.5 0 0 0 4 21.5Z"/><path d="M9 7.5h6M9 11h6M9 14.5h4"/>'),
    ("11.5", "Эксперт",
     "Глубокий анализ, точные формулировки, аргументы и технические детали.",
     "Настрой мой постоянный стиль общения: отвечай как компетентный эксперт. Обосновывай выводы, используй точные термины и проверяемые факты, раскрывай существенные риски и ограничения. Глубину выбирай по задаче.",
     '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>'),
    ("11.6", "Собеседник",
     "Внимательно слушает, задаёт уместные вопросы и помогает сформулировать мысли, не навязывая советы.",
     "Настрой мой постоянный стиль общения: внимательно слушай, учитывай контекст, задавай уместные уточняющие вопросы и не навязывай советы, когда я их не прошу. На прямой вопрос отвечай по существу.",
     '<path d="M20 13.5a7.5 7.5 0 0 1-11 6.7L4 21l1-4.4A7.5 7.5 0 1 1 20 13.5Z"/>'),
]
STYLE_TOAST = "Скопировано. Отправьте запрос своему агенту в Telegram"


def style_cards():
    out = []
    for sid, name, desc, prompt, icon in STYLES:
        anchor = "s-" + sid.replace(".", "-")
        out.append(
            f'<article class="stc" id="{anchor}">'
            f'<div class="stc-h"><span class="sn">{sid}</span>'
            f'<span class="stc-i">{svg(icon, 20)}</span><b>{name}</b></div>'
            f'<p>{desc}</p>'
            f'<details class="stpv"><summary>Текст запроса</summary><p>{e(prompt)}</p></details>'
            f'<button class="btn stc-b" type="button" data-copy="{e(prompt)}" data-toast="{STYLE_TOAST}">Скопировать запрос</button>'
            f'</article>')
    return "\n".join(out)


def preset_cards():
    return "\n".join(
        f'<article class="pc"><span class="sn">{e(p["num"])}</span><b>{e(p["title"])}</b>'
        f'<p>{e(p["summary"])}</p>'
        f'<div class="exq2">«{e(p["example"])}»</div></article>'
        for p in CAT["presets"]
    )


def chips():
    return "\n".join(
        f'<button class="chip2" type="button" aria-pressed="false" data-cat="{e(c["slug"])}">'
        f'{e(c["title"])}</button>'
        for c in CAT["categories"]
    )


def scenario_cards():
    out = []
    for s in CAT["scenarios"]:
        if s["status"] == "available":
            badge = '<span class="st">Доступно</span>'
        elif s["status"] == "needs_connection":
            badge = '<span class="st need">Нужно подключение</span>'
        else:
            badge = '<span class="st dev">В разработке</span>'
        req = f'<span class="tag">Что потребуется: {e(s["requires"])}</span>' if s["requires_known"] else ""
        tags = "".join(f'<span class="tag">{e(t)}</span>' for t in s["tags"][:2])
        search = " ".join([s["title"], s["summary"], " ".join(s["tags"]), s["category_title"]])
        out.append(
            f'<article class="sc" data-cat="{e(s["category"])}" data-id="{e(s["id"])}" data-search="{e(search)}">'
            f'<div class="head"><span class="sn">{e(s["num"])}</span></div>'
            f'<b>{e(s["title"])}</b>'
            f'<p>{e(s["summary"])}</p>'
            f'<div class="ex">«{e(s["examples"][0])}»</div>'
            f'<div class="meta">{badge}{tags}{req}</div>'
            f'<button class="cp" data-copy="{e(s["copy_text"])}">Скопировать и добавить к себе в агента</button>'
            '</article>'
        )
    return "\n".join(out)


def faq():
    return "\n".join(
        f'<details><summary>{e(f["q"])}</summary><p>{e(f["a"])}</p></details>'
        for f in CAT["faq"]
    )


PUBLIC_DATA = json.dumps({"scenarios": [
    {k: s[k] for k in ("num", "id", "title", "summary", "category", "category_title",
                       "tags", "copy_text", "status")}
    for s in CAT["scenarios"]
], "integrations": CAT.get("integrations", []),
    "faq": CAT.get("faq", [])}, ensure_ascii=False, separators=(",", ":"))

BODY = """
<header><div class="wrap"><a class="logo" href="/"><i></i><span>Агентня</span></a>
<nav><a href="/skills-v2">Навыки</a><a href="/compare">Сравнение</a><a href="/#H06">Пилот</a>
<a href="/what">Что это</a><a href="/market">Рынок</a><a href="/analogs">Альманах</a><a href="#block-06-all">Все навыки</a>
<a class="cta-nav" href="https://gera.ppai.online">Веб-кабинет</a></nav></div></header>

<main>
<section class="p-hero" id="block-01-hero">
  <div class="wrap">
    <div class="bhead"><span class="bnum">01</span><span class="blabel">Главное</span></div>
    <h1>Что может ваш агент?</h1>
    <form class="ask" id="askForm" autocomplete="off">
      <input id="askInput" type="text" name="q" aria-label="Ваш вопрос"
             placeholder="Что вам интересно? Спросите, чем агент может помочь…">
      <button type="submit" aria-label="Отправить вопрос"><svg width="17" height="17" viewBox="0 0 24 24"
        fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 19V5M6 11l6-6 6 6"/></svg></button>
    </form>
    <div class="askex">
      <button class="exq" type="button">Что агент умеет?</button>
      <button class="exq" type="button">Как он поможет в работе?</button>
      <button class="exq" type="button">Как подключить Google Календарь к iPhone?</button>
    </div>
    <div class="exqline">
      <button type="button" data-quick="skill">Создать свой навык</button>
      <button type="button" data-quick="idea">Предложить новый навык</button>
      <button type="button" data-quick="faq">Частые вопросы</button>
    </div>
  </div>
</section>

<section class="p-how" id="block-02-how">
  <div class="wrap">
    <div class="bhead"><span class="bnum">02</span><span class="blabel">Как это работает</span></div>
    <div class="steps">
      <div class="step"><i>@@IC_PUZZLE@@</i><b>Выберите, что вам нужно</b><span>Например, составить план дня или разобраться в документе</span></div>
      <div class="step"><i>@@IC_CHAT@@</i><b>Расскажите об этом агенту</b><span>Скопируйте готовый запрос или напишите своими словами в Telegram</span></div>
      <div class="step"><i>@@IC_CHECK@@</i><b>Получите результат</b><span>Агент уточнит детали, если нужно, и поможет выполнить задачу</span></div>
    </div>
  </div>
</section>

<section class="blk g3sec" id="block-03-google">
  <div class="wrap">
    <div class="bhead"><span class="bnum">03</span><span class="blabel">Google</span></div>
    <h2 class="bt">Google — основа вашего помощника</h2>
    <p class="bsub">Подключите Google-аккаунт, чтобы агент помогал с расписанием, почтой и документами.
      Вы сами выбираете, к каким сервисам дать доступ.</p>
    <div class="g3grid">
@@GOOGLE@@
    </div>
    <p class="gtail">Все сервисы помечены «В разработке»: пометка снимается только после проверки на тестовом аккаунте.</p>
    <div class="gone">
      <button class="btn btn-main" data-copy="@@GCTA@@"><svg width="15" height="15" viewBox="0 0 24 24"
        fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"
        aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2.4"/><path d="M15 5.5H6a2 2 0 0 0-2 2V16"/></svg>
        Подключить свой Google через агента</button>
      <span class="hint" data-aftercopy="Отправьте этот запрос своему агенту в Telegram"></span>
    </div>
  </div>
</section>

<section class="blk" id="block-04-basics">
  <div class="wrap">
    <div class="bhead"><span class="bnum">04</span><span class="blabel">Ваш агент уже может больше</span></div>
    <h2 class="bt">Ваш агент уже может больше</h2>
    <p class="bsub">После подключения Google агент не просто читает письма: он анализирует информацию,
      выделяет важные события, задачи и возможности улучшить работу.</p>
    <div class="b2">
@@BASICS@@
    </div>
    <p class="fnote">Все шесть навыков помечены «В разработке»: работа с почтой, календарём, диском,
      Telegram и Bitrix24 требует разрешений и проверки на тестовом аккаунте, поэтому статус снимается только после испытаний.</p>
    <div class="shead"><h3>Навыки для вашего бизнеса</h3><span class="tagq">04.7</span></div>
    <p>Заказные навыки — по заявке. Расчёт стоимости идёт через PPAI TECH, своего расчётного движка нет.</p>
    <div class="b4">
@@BYREQ@@
    </div>
    <div class="reqbar">
      <button class="btn btn-main" id="copyByReq" type="button" disabled>Скопировать заявку</button>
      <span id="byReqNote">Ничего не выбрано. Отметьте карточки — заявка соберётся из их названий.</span>
    </div>

    <div class="shead"><h3>Автоматизации отдела продаж</h3><span class="tagq">04.8</span></div>
    <p>Агент сам реагирует на новые сделки, письма и важные сроки — по вашим правилам.</p>

    <div class="shead sub"><h3>Готовые к настройке</h3><span class="tagq">10 сценариев · копируется промпт</span></div>
    <p>Кнопка копирует полный текст: отправьте его своему агенту в Telegram, он проверит доступы и уточнит параметры.
      Копирование ничего не включает у вас и не читает CRM.</p>
    <div class="a15">
@@AUTO_READY@@
    </div>

    <div class="shead sub"><h3>Заказные</h3><span class="tagq">5 сценариев · по заявке</span></div>
    <p>Настраиваются под задачу. Отметьте интересующие — заявка соберётся из названий.</p>
    <div class="a15">
@@AUTO_CUSTOM@@
    </div>
    <div class="reqbar">
      <button class="btn" id="copyAuto" type="button" disabled>Скопировать заявку</button>
      <span id="autoNote">Пять заказных сценариев: A03, A07, A11, A12, A13.</span>
    </div>
    <p class="fnote">Копирование не отправляет ничего никуда: текст заявки или промпта попадает в буфер обмена, отправляете вы.
      Персональные данные, токены и номера сделок на публичной странице не подставляются.
      «Скопировано» не значит «включено»: готовность сценария подтверждается проверкой у вас.</p>
  </div>
</section>



<section class="blk" id="block-11-communication-style">
  <div class="wrap">
    <div class="bhead"><span class="bnum">11</span><span class="blabel">Выберите стиль общения</span></div>
    <h2 class="bt">Выберите стиль общения</h2>
    <p class="bsub">Ваш агент может общаться так, как удобно вам. Выберите подходящий стиль или настройте его своими словами.</p>
    <p class="bhint">Скопируйте запрос и отправьте его своему агенту в Telegram.</p>
    <div class="styles3">
@@STYLES@@
    </div>
    <div class="ownstyle">
      <label class="osf" for="ownStyle"><span>Свой стиль</span>
        <input id="ownStyle" type="text" placeholder="Опишите, как вы хотите, чтобы агент общался с вами…" aria-label="Свой стиль общения">
      </label>
      <button class="btn btn-main" id="copyOwn" type="button">Скопировать запрос</button>
      <button class="btn" id="resetStyle" type="button" data-copy="Сбрось мои сохранённые предпочтения по стилю общения и верни стандартный стиль. Другие настройки не меняй." data-toast="Скопировано. Отправьте запрос своему агенту в Telegram">Вернуть стандартный стиль</button>
    </div>
    <p class="fnote">Пример: «Общайся дружелюбно, отвечай по делу, технические вопросы объясняй подробно».
      Копирование ничего не меняет у вас: постоянное сохранение стиля подтверждает сам агент.</p>
  </div>
</section>

<section class="blk" id="block-06-all">
  <div class="wrap">
    <div class="bhead"><span class="bnum">06</span><span class="blabel">Все навыки</span></div>
    <h2 class="bt">Все навыки</h2>
    <p class="bsub">Поиск по названию, задаче и синонимам, фильтр по восьми жизненным категориям.
      Сценарии ниже отбираются по этим условиям.</p>
    <div class="tools">
      <label class="search"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#8e8e93"
        stroke-width="2.4" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.6-3.6"/></svg>
        <input id="q" type="search" placeholder="Письма, встречи, документы…" aria-label="Поиск по навыкам"></label>
      <div class="chips">
@@CHIPS@@
        <button class="chip2" type="button" id="reset">Сбросить</button>
      </div>
    </div>
    <p class="count" id="count">Показано 30 из 30 сценариев</p>
  </div>
</section>

<section class="blk" id="block-07-scenarios">
  <div class="wrap">
    <div class="bhead"><span class="bnum">07</span><span class="blabel">Стартовые сценарии</span></div>
    <h2 class="bt">Стартовые сценарии</h2>
    <p class="bsub">Тридцать понятных задач. Скопируйте запрос и отправьте своему агенту — он уточнит детали.</p>
    <div class="s30">
@@SCEN@@
    </div>
    <div class="empty" id="empty">Ничего не нашлось. Сбросьте фильтр или спросите иначе: «письма», «встречи», «документы».</div>
  </div>
</section>

<section class="blk" id="block-05-presets">
  <div class="wrap">
    <div class="bhead"><span class="bnum">05</span><span class="blabel">Подберите под себя</span></div>
    <h2 class="bt">Подберите под себя</h2>
    <p class="bsub">Восемь готовых наборов. Их можно смешивать, менять или пропустить: это не роль и не тариф.</p>
    <div class="p8">
@@PRESETS@@
    </div>
  </div>
</section>

</main>

<footer class="pf"><div class="wrap">
  <span>Агентня — персональные ИИ-агенты. Каталог навыков v2.0.</span>
  <span><a href="/what">Что это</a> · <a href="/skills">Навыки</a> · <a href="https://gera.ppai.online">Веб-кабинет</a></span>
</div></footer>

<div class="chat" id="chatPanel" role="dialog" aria-modal="false" aria-label="Подбор навыка" aria-hidden="true">
  <div class="chat-h"><span>Подбор навыка</span><button id="chatClose" type="button" aria-label="Закрыть">×</button></div>
  <div class="chat-log" id="chatLog" role="log" aria-live="polite"></div>
  <div class="chat-note">Подбираю по каталогу этой страницы — без ИИ-модели и без доступа к вашему агенту. Полный диалог — с вашим агентом в Telegram.</div>
  <div class="chat-f">
    <input id="chatInput" type="text" placeholder="Например: я менеджер по продажам" aria-label="Ваш вопрос">
    <button id="chatSend" type="button" aria-label="Отправить">→</button>
  </div>
</div>
<div class="toast" id="toast" role="status" aria-live="polite"></div>
<script type="application/json" id="cat">@@DATA@@</script>
<script>@@JS@@</script>
"""

HEAD = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<link rel="icon" type="image/svg+xml" href="/static/agentnya-favicon.svg">
<link rel="icon" type="image/png" sizes="32x32" href="/static/agentnya-favicon-32.png">
<link rel="apple-touch-icon" href="/static/agentnya-apple-touch-icon.png">
<meta name="theme-color" content="#0071e3"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Навыки Агентни — что может ваш агент</title>
<meta name="description" content="Каталог навыков Агентни: Google Календарь, почта, документы, сводки и 30 готовых сценариев с примерами запросов.">
<link rel="canonical" href="https://agentnya.ppai.online/skills">
<meta property="og:type" content="website">
<meta property="og:title" content="Что может ваш агент — навыки Агентни">
<meta property="og:description" content="Выберите задачу, скопируйте запрос и отправьте своему агенту в Telegram.">
<meta property="og:url" content="https://agentnya.ppai.online/skills">
<meta property="og:site_name" content="Агентня">
<meta property="og:locale" content="ru_RU">
<link rel="stylesheet" href="/static/agentnya.css?v=51">
<style>@@CSS@@</style></head>
<body>
"""

html_out = (HEAD + BODY)
html_out = (html_out
            .replace("@@CSS@@", CSS)
            .replace("@@GOOGLE@@", google_cards())
            .replace("@@BASICS@@", basic_cards())
            .replace("@@BYREQ@@", by_request_cards())
            .replace("@@AUTO_READY@@", automation_cards("ready"))
            .replace("@@AUTO_CUSTOM@@", automation_cards("custom"))
            .replace("@@STYLES@@", style_cards())
            .replace("@@PRESETS@@", preset_cards())
            .replace("@@CHIPS@@", chips())
            .replace("@@SCEN@@", scenario_cards())
            .replace("@@FAQ@@", faq())
            .replace("@@IC_PUZZLE@@", STEP_ICON[0])
            .replace("@@IC_CHAT@@", STEP_ICON[1])
            .replace("@@IC_CHECK@@", STEP_ICON[2])
            .replace("@@GCTA@@", html.escape(GOOGLE_CTA, quote=True))
            .replace("@@DATA@@", PUBLIC_DATA)
            .replace("@@JS@@", JS)
            + "</body></html>\n")

for name in ("skills.html", "skills-v2.html"):
    path = os.path.join(HERE, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html_out)
    print(name, os.path.getsize(path), "байт")
print("сценариев:", len(CAT["scenarios"]), "google:", len(CAT["google"]),
      "базовых:", len(CAT["basics"]), "пресетов:", len(CAT["presets"]))
