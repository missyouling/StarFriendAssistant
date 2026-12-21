/* Gate 13C · 公开双栏图解使用手册：目录滚动高亮 + 平滑定位（零内联脚本，遵守 CSP） */
(function () {
  'use strict';

  var toc = document.getElementById('manualToc');
  var body = document.getElementById('manualBody');
  if (!toc || !body) { return; }

  var links = Array.prototype.slice.call(toc.querySelectorAll('a[data-toc]'));
  if (!links.length) { return; }

  var targets = links.map(function (a) {
    return document.getElementById(a.getAttribute('data-toc'));
  });

  function setActive(id) {
    links.forEach(function (a) {
      var on = a.getAttribute('data-toc') === id;
      a.classList.toggle('on', on);
      if (on) { a.setAttribute('aria-current', 'true'); } else { a.removeAttribute('aria-current'); }
    });
  }

  // 点击目录：平滑滚动并更新高亮（降低 sticky 顶栏遮挡）
  links.forEach(function (a) {
    a.addEventListener('click', function (ev) {
      var id = a.getAttribute('data-toc');
      var el = document.getElementById(id);
      if (!el) { return; }
      ev.preventDefault();
      try {
        el.scrollIntoView({ behavior: 'smooth', block: 'start' });
      } catch (e) {
        el.scrollIntoView();
      }
      setActive(id);
      if (window.history && window.history.replaceState) {
        window.history.replaceState(null, '', '#' + id);
      }
    });
  });

  function pickByScroll() {
    var probe = window.scrollY + Math.max(120, window.innerHeight * 0.22);
    var current = targets[0];
    for (var i = 0; i < targets.length; i++) {
      var el = targets[i];
      if (!el) { continue; }
      var top = el.getBoundingClientRect().top + window.scrollY;
      if (top <= probe) { current = el; }
    }
    if (current) { setActive(current.id); }
  }

  // 优先 IntersectionObserver（更平滑），不支持时回退到滚动监听
  if (window.IntersectionObserver) {
    var visible = {};
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) {
        visible[en.target.id] = en.isIntersecting ? en.intersectionRatio : 0;
      });
      var bestId = '';
      var bestScore = -1;
      targets.forEach(function (el) {
        if (!el) { return; }
        var score = visible[el.id] || 0;
        if (score > bestScore) { bestScore = score; bestId = el.id; }
      });
      if (bestScore >= 0 && bestId) { setActive(bestId); }
      pickByScroll();
    }, { rootMargin: '-12% 0px -58% 0px', threshold: [0, 0.15, 0.35, 0.6, 1] });
    targets.forEach(function (el) { if (el) { observer.observe(el); } });
  }

  var ticking = false;
  window.addEventListener('scroll', function () {
    if (ticking) { return; }
    ticking = true;
    window.requestAnimationFrame(function () {
      ticking = false;
      pickByScroll();
    });
  }, { passive: true });

  if (window.location.hash) {
    var id = window.location.hash.slice(1);
    if (document.getElementById(id)) { setActive(id); }
  }
  pickByScroll();
})();
