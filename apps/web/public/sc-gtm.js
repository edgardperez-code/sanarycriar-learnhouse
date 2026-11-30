/* Sanar y Criar: Google Tag Manager. Off unless NEXT_PUBLIC_SC_GTM_ID is set
 * (runtime config). Only loads on the public pages listed here, and never when
 * the address (or the previous one) carries the test result (it says something
 * about a child), a token or an email: the tags of the container read whole
 * URLs. Once loaded, moving inside the app to such an address becomes a full
 * page load, so that page starts without the container. */
(function (w, d) {
  function sensitive(text) {
    var s = String(text || '')
    // ASCII only, so a stray % never throws nor hides what comes after it.
    for (var i = 0; i < 4; i++) {
      s = s.replace(/%([0-7][0-9a-f])/gi, function (_, h) { return String.fromCharCode(parseInt(h, 16)) })
    }
    return /(resultado|token|code|password|email|user)[\w-]*=/i.test(s)
  }
  function allowedPath(path) {
    return /^\/(signup|regalo|store|courses)?\/?$/.test(path) || /^\/(store\/offers|course)\/[\w-]+\/?$/.test(path)
  }
  function load() {
    var id = ((w.__RUNTIME_CONFIG__ || {}).NEXT_PUBLIC_SC_GTM_ID || '').trim()
    var here = w.location
    if (w.__scGtm || !/^GTM-[A-Z0-9]+$/.test(id) || !allowedPath(here.pathname)) return
    if (sensitive(here.search) || sensitive(here.hash) || sensitive(d.referrer)) return
    w.__scGtm = true
    guard()
    w.dataLayer = w.dataLayer || []
    w.dataLayer.push({ 'gtm.start': new Date().getTime(), event: 'gtm.js' })
    var s = d.createElement('script')
    s.async = true
    s.src = 'https://www.googletagmanager.com/gtm.js?id=' + id
    d.head.appendChild(s)
  }
  function guard() {
    ;[['pushState', 'assign'], ['replaceState', 'replace']].forEach(function (pair) {
      var original = w.history[pair[0]]
      w.history[pair[0]] = function (state, title, url) {
        if (url != null && sensitive(url)) return w.location[pair[1]](String(url))
        return original.apply(this, arguments)
      }
    })
    w.addEventListener('popstate', function (event) {
      if (!sensitive(w.location.search)) return
      event.stopImmediatePropagation()
      w.location.reload()
    }, true)
  }
  // The sign-up page calls this too: it may be reached without a page load.
  w.__scGtmLoad = load
  load()
})(window, document)
