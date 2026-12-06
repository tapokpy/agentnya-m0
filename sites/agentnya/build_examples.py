#!/usr/bin/env python3
"""Сборка единого блока 18 примеров (W05 · AI03).

Источник: data/examples.json (10 диалогов H02 + 8 примеров /what) и data/skills-catalog.json
(категории навыков для H09). Результат: examples.js — данные + компоненты,
подключается на главной и на /what.
HTML руками не править: правки живут в data/examples.json.
"""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
DATA = ROOT / "data" / "examples.json"
OUT = ROOT / "examples.js"

TPL = """/* Агентня · блок 18 примеров — сгенерировано build_examples.py, не править руками */
window.AGENTNYA_EXAMPLES = __DATA__;
window.AGENTNYA_CATS = __CATS__;

(function () {
  function mount(id, opts) {
    var host = document.getElementById(id);
    if (!host) return;
    opts = opts || {};
    var items = window.AGENTNYA_EXAMPLES;
    var i = 0, timer = null, paused = false;
    var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var rotate = opts.rotate === false ? 0 : (opts.delay || 2000);

    host.className = 'ex18';
    host.innerHTML =
      '<div class="ehead"><div class="av">А</div><div><b>Ваш личный агент</b><small>в сети</small></div>' +
      '<div class="ecnt"><span class="cn">1</span> / ' + items.length + '</div></div>' +
      '<div class="ebody"></div><div class="eneed"></div>' +
      '<div class="enav"><button type="button" class="eprev" aria-label="Предыдущий пример">\u2190</button>' +
      '<button type="button" class="enext" aria-label="Следующий пример">\u2192</button>' +
      '<button type="button" class="epause">Пауза</button>' +
      '<div class="edots"></div></div>';

    var body = host.querySelector('.ebody'),
        need = host.querySelector('.eneed'),
        cnt = host.querySelector('.cn'),
        dots = host.querySelector('.edots'),
        btn = host.querySelector('.epause');

    items.forEach(function () { dots.appendChild(document.createElement('i')); });

    function render() {
      var d = items[i];
      body.className = 'ebody fade';
      body.innerHTML = '<div class="em u"></div><div class="em a"></div>' +
        '<div class="et">Что сделает агент</div><ol class="es">' +
        d.steps.map(function (x) { return '<li></li>'; }).join('') + '</ol>';
      body.querySelector('.em.u').textContent = d.ask;
      body.querySelector('.em.a').textContent = d.reply;
      body.querySelectorAll('.es li').forEach(function (li, n) { li.textContent = d.steps[n]; });
      need.innerHTML = '<span class="tag"></span><span>\u00b7 Демонстрация сценария</span>';
      need.querySelector('.tag').textContent = d.need;
      cnt.textContent = i + 1;
      [].forEach.call(dots.children, function (el, n) { el.className = (n === i ? 'on' : ''); });
    }
    function go(step) { i = (i + step + items.length) % items.length; render(); }
    function start() { if (reduce || paused || timer || !rotate) return; timer = setInterval(function () { go(1); }, rotate); }
    function stop() { if (timer) { clearInterval(timer); timer = null; } }

    host.querySelector('.enext').onclick = function () { go(1); };
    host.querySelector('.eprev').onclick = function () { go(-1); };
    btn.onclick = function () { paused = !paused; btn.textContent = paused ? 'Дальше' : 'Пауза'; paused ? stop() : start(); };
    host.addEventListener('mouseenter', stop);
    host.addEventListener('mouseleave', start);
    host.addEventListener('focusin', stop);
    host.addEventListener('focusout', start);

    render();
    start();
    window.__agentnyaExamples = { go: go, stop: stop, count: items.length };
  }
  /* H09: раскрываемые категории навыков (AI05) */
  function mountCats() {
    var cards = document.querySelectorAll('[data-cat-open]');
    [].forEach.call(cards, function (card) {
      var slug = card.getAttribute('data-cat-open');
      var cat = (window.AGENTNYA_CATS || []).filter(function (c) { return c.slug === slug; })[0];
      if (!cat) return;
      var box = card.querySelector('.catlist');
      if (!box) {
        box = document.createElement('div');
        box.className = 'catlist';
        card.appendChild(box);
      }
      box.innerHTML = cat.items.map(function (it) {
        return '<div class="citem"><span class="cnum2"></span><b></b><p></p></div>';
      }).join('') + '<a class="clink" href="/skills-v2">Все навыки и автоматизации →</a>';
      [].forEach.call(box.querySelectorAll('.citem'), function (el, n) {
        var it = cat.items[n];
        el.querySelector('.cnum2').textContent = it.num;
        el.querySelector('b').textContent = it.title;
        el.querySelector('p').textContent = it.summary;
      });
      card.classList.add('expandable');
      card.setAttribute('role', 'button');
      card.setAttribute('tabindex', '0');
      card.setAttribute('aria-expanded', 'false');
      function toggle() {
        var open = card.classList.toggle('open');
        card.setAttribute('aria-expanded', open ? 'true' : 'false');
      }
      card.addEventListener('click', function (e) {
        if (e.target.closest('a')) return;
        toggle();
      });
      card.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); }
      });
    });
  }
  window.mountCats = mountCats;
  document.addEventListener('DOMContentLoaded', mountCats);

  window.mountExamples = mount;
  document.addEventListener('DOMContentLoaded', function () {
    var host = document.querySelector('[data-examples]');
    if (host) mount(host.id);
  });
})();
"""


def main() -> int:
    data = json.loads(DATA.read_text(encoding="utf-8"))
    catalog = json.loads((ROOT / "data" / "skills-catalog.json").read_text(encoding="utf-8"))
    cats = []
    for c in catalog["categories"]:
        items = [{"num": s["num"], "title": s["title"], "summary": s["summary"]}
                 for s in catalog["scenarios"] if s["category"] == c["slug"]]
        cats.append({"slug": c["slug"], "title": c["title"], "items": items})
    empty = [c["slug"] for c in cats if not c["items"]]
    if empty:
        print("категории без сценариев: " + ", ".join(empty), file=sys.stderr)
    if len(data) != 18:
        print(f"ожидалось 18 примеров, в источнике {len(data)}", file=sys.stderr)
        return 1
    ids = {d["id"] for d in data}
    if len(ids) != len(data):
        print("дубли идентификаторов", file=sys.stderr)
        return 1
    js = (TPL.replace("__DATA__", json.dumps(data, ensure_ascii=False, indent=0))
             .replace("__CATS__", json.dumps(cats, ensure_ascii=False, indent=0)))
    OUT.write_text(js, encoding="utf-8")
    print(f"examples.js: {len(js.encode('utf-8'))} байт, {len(data)} примеров, "
          f"{len(cats)} категорий / {sum(len(c['items']) for c in cats)} навыков")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
