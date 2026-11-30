/* Sanar y Criar: Google Tag Manager, only with consent. Off unless
 * NEXT_PUBLIC_SC_GTM_ID is set (runtime config). The choice lives in the cookie
 * `sc_medicion` ("si" | "no"), shared with the website (its medicion.js).
 * Even accepted, it only loads on the public pages listed here, and never when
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
  function choice() {
    var m = String(d.cookie || '').match(/(?:^|; )sc_medicion=(si|no)(?:;|$)/)
    return m ? m[1] : ''
  }
  function save(value) {
    var domain = /(^|\.)sanarycriarve\.com$/.test(w.location.hostname || '') ? '; domain=.sanarycriarve.com' : ''
    var secure = w.location.protocol === 'https:' ? '; secure' : ''
    d.cookie = 'sc_medicion=' + value + '; path=/; max-age=15552000; samesite=lax' + domain + secure
  }
  function load() {
    var id = ((w.__RUNTIME_CONFIG__ || {}).NEXT_PUBLIC_SC_GTM_ID || '').trim()
    var here = w.location
    if (w.__scGtm || !/^GTM-[A-Z0-9]+$/.test(id) || !allowedPath(here.pathname)) return
    if (sensitive(here.search) || sensitive(here.hash) || sensitive(d.referrer)) return
    var chosen = choice()
    if (chosen === '') return ask()
    if (chosen !== 'si') return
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
  function ask() {
    if (!d.body || d.getElementById('sc-medicion')) return
    var site = ((w.__RUNTIME_CONFIG__ || {}).NEXT_PUBLIC_SC_SITE_URL || 'https://www.sanarycriarve.com').replace(/\/+$/, '')
    var box = d.createElement('div')
    box.id = 'sc-medicion'
    box.setAttribute('role', 'region')
    box.setAttribute('aria-label', 'Aviso de cookies')
    box.style.cssText = 'position:fixed;z-index:40;left:16px;right:16px;bottom:16px;max-width:30rem;padding:1.1rem 1.25rem;border-radius:20px;background:#190933;color:#FDF5EE;box-shadow:0 18px 50px -18px rgba(25,9,51,.6);font-size:.9375rem;line-height:1.5'
    var p = d.createElement('p')
    p.style.cssText = 'margin:0 0 .9rem'
    p.appendChild(d.createTextNode('¿Nos dejas usar cookies de medición para saber qué páginas sirven y cómo funcionan nuestros anuncios? Puedes rechazarlas y todo sigue igual. '))
    var a = d.createElement('a')
    a.href = site + '/privacidad'
    a.target = '_blank'
    a.rel = 'noopener'
    a.textContent = 'Más información'
    a.style.cssText = 'color:#BBBBFF;text-decoration:underline'
    p.appendChild(a)
    var row = d.createElement('div')
    row.style.cssText = 'display:flex;flex-wrap:wrap;gap:.6rem'
    ;[['Rechazar', 'no'], ['Aceptar', 'si']].forEach(function (option) {
      var b = d.createElement('button')
      b.type = 'button'
      b.textContent = option[0]
      b.style.cssText = 'flex:1 1 8rem;min-height:44px;padding:0 1.1rem;border-radius:999px;font-weight:600;font-size:.9375rem;cursor:pointer;border:1.5px solid #FDF5EE;' +
        (option[1] === 'si' ? 'background:#FDF5EE;color:#190933' : 'background:transparent;color:#FDF5EE')
      b.addEventListener('click', function () {
        save(option[1])
        box.remove()
        load()
      })
      row.appendChild(b)
    })
    box.appendChild(p)
    box.appendChild(row)
    d.body.appendChild(box)
    // Moving inside the app to a page that does not measure: ask another time.
    var watch = w.setInterval(function () {
      if (allowedPath(w.location.pathname) && box.parentNode) return
      w.clearInterval(watch)
      box.remove()
    }, 500)
  }
  // The sign-up page calls this too: it may be reached without a page load.
  w.__scGtmLoad = load
  load()
})(window, document)
