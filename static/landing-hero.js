/* The landing hero's clip (templates/_landing_hero.html). It is marked
   autoplay, and its poster is its first frame, the empty Packet Builder, so
   the loop starts where it ends. A visitor who prefers reduced motion gets
   the clip paused on its still poster instead (data-still-poster: a frame
   with the four files in order, never the empty drop zone) and the player's
   controls. The clip follows the setting if it changes. Loaded right after
   the <video>, before it has data to play. */
(function () {
    var query = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

    function apply(video) {
        if (!video.hasAttribute('data-poster')) {
            video.setAttribute('data-poster', video.getAttribute('poster') || '');
        }
        if (query && query.matches) {
            video.removeAttribute('autoplay');
            video.autoplay = false;
            video.pause();
            var still = video.getAttribute('data-still-poster');
            if (still) video.setAttribute('poster', still);
            video.controls = true;
        } else if (video.controls) {
            video.setAttribute('poster', video.getAttribute('data-poster'));
            video.controls = false;
            var playing = video.play();
            if (playing && playing.catch) playing.catch(function () {});
        }
    }

    function each(fn) {
        var videos = document.querySelectorAll('video[data-hero-clip]');
        for (var i = 0; i < videos.length; i++) fn(videos[i]);
    }

    var current = document.currentScript && document.currentScript.parentNode
        && document.currentScript.parentNode.querySelector('video[data-hero-clip]');
    if (current) apply(current);
    if (query && !window.__docistHeroWatch) {
        window.__docistHeroWatch = true;
        var onChange = function () { each(apply); };
        if (query.addEventListener) query.addEventListener('change', onChange);
        else if (query.addListener) query.addListener(onChange);
    }
})();
