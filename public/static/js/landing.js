// The landing page's motion: sections that rise into place as they scroll in
// (left still for people who ask for less motion), the features timeline
// filling in as it is read, and menu links that glide to their section. The
// shooting stars in the hero are CSS only.

document.addEventListener('DOMContentLoaded', () => {
    setupReveal();
    setupTimeline();
    setupGlide();
});

// Menu links glide to their section instead of jumping there, and the
// wordmark glides back to the top. People who ask for less motion get the
// jump. Turning the wheel or touching the screen stops a glide midway.
function setupGlide() {
    const still = window.matchMedia('(prefers-reduced-motion: reduce)');

    document.addEventListener('click', (event) => {
        if (event.defaultPrevented || event.button !== 0
            || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const link = event.target.closest('a[href^="#"], a.brand');
        if (!link) return;

        let target = null;
        let hash = '';
        if (link.classList.contains('brand')) {
            if (new URL(link.href).pathname !== location.pathname) return;
        } else {
            hash = link.getAttribute('href');
            target = document.getElementById(decodeURIComponent(hash.slice(1)));
            if (!target) return;
        }

        event.preventDefault();
        const margin = target ? parseFloat(getComputedStyle(target).scrollMarginTop) || 0 : 0;
        const y = target ? target.getBoundingClientRect().top + window.scrollY - margin : 0;
        glideTo(y, still.matches);
        history.pushState(null, '', hash || location.pathname + location.search);
        if (target) {
            // Keyboard users carry on from the section they asked for.
            target.setAttribute('tabindex', '-1');
            target.focus({ preventScroll: true });
        }
    });

    const stop = () => cancelAnimationFrame(glideTo.frame);
    ['wheel', 'touchstart', 'keydown'].forEach((name) => window.addEventListener(name, stop, { passive: true }));
}

function glideTo(y, instant) {
    const end = Math.max(0, Math.min(y, document.documentElement.scrollHeight - window.innerHeight));
    const start = window.scrollY;
    const distance = end - start;
    cancelAnimationFrame(glideTo.frame);
    if (instant || Math.abs(distance) < 2) {
        window.scrollTo(0, end);
        return;
    }

    // Longer trips take a little longer, up to just over a second.
    const duration = Math.min(1100, 450 + Math.abs(distance) * 0.2);
    const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
    const began = performance.now();

    function step(now) {
        const t = Math.min(1, (now - began) / duration);
        window.scrollTo(0, start + distance * ease(t));
        if (t < 1) glideTo.frame = requestAnimationFrame(step);
    }

    glideTo.frame = requestAnimationFrame(step);
}

function setupReveal() {
    window.__revealed = true;
    const root = document.documentElement;
    if (!root.classList.contains('reveal-ready')) return;

    const seen = new IntersectionObserver((entries) => {
        for (const entry of entries) {
            if (!entry.isIntersecting) continue;
            entry.target.classList.add('is-in');
            seen.unobserve(entry.target);
        }
    }, { rootMargin: '0px 0px -8% 0px', threshold: 0.12 });

    document.querySelectorAll('[data-reveal]').forEach((el) => seen.observe(el));
}

// The rail down the features list turns green up to the reading line, a
// little below the middle of the screen, and each step it reaches is marked.
function setupTimeline() {
    const list = document.querySelector('.lp-timeline');
    if (!list) return;
    const steps = [...list.querySelectorAll('.lp-step')];
    const stop = 10; // from the top of a step to the middle of its stop
    let queued = false;

    function update() {
        queued = false;
        const top = list.getBoundingClientRect().top;
        const line = window.innerHeight * 0.6 - top;
        const last = steps[steps.length - 1].offsetTop;
        list.style.setProperty('--fill', `${Math.max(0, Math.min(last, line - stop))}px`);
        for (const step of steps) step.classList.toggle('is-passed', step.offsetTop + stop <= line);
    }

    function queue() {
        if (queued) return;
        queued = true;
        requestAnimationFrame(update);
    }

    update();
    window.addEventListener('scroll', queue, { passive: true });
    window.addEventListener('resize', queue);
}
