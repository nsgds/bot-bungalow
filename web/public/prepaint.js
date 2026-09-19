/* Pre-paint colour scheme, body face, text size and sidebar width. A
 * blocking classic script in
 * <head>: it must run
 * before the body paints, and the CSP is script-src 'self' with no inline
 * allowance, so it is an external file rather than an inline block. It
 * reads the UNSCOPED hint the app writes on every scheme change (the key and
 * the reason it is unscoped are in src/lib/theme.ts, SCHEME_HINT_KEY) and
 * sets data-scheme on <html>; the tokens for that id live in tokens.css.
 * The app re-applies the server's choice after /api/me and rewrites the
 * hint, so this only bridges the reload. The default scheme is the absence
 * of the attribute. Only a plausible id (the server's own shape rule) is
 * applied — an id with no matching CSS block simply paints the default. */
(function () {
  try {
    var id = localStorage.getItem("bungalow.scheme");
    if (id && id !== "lavender-light" && /^[a-z][a-z0-9-]{0,31}$/.test(id)) {
      document.documentElement.setAttribute("data-scheme", id);
    }
  } catch (error) {
    /* storage unavailable: paint the default */
  }
  /* The body face and text size (src/lib/text.ts): the same shape rule
   * and the same "default is no attribute" convention; fonts.css maps
   * data-font / data-size to the face and the root size. */
  try {
    var font = localStorage.getItem("bungalow.font");
    if (font && font !== "system" && /^[a-z][a-z0-9-]{0,31}$/.test(font)) {
      document.documentElement.setAttribute("data-font", font);
    }
    var size = localStorage.getItem("bungalow.size");
    if (size && size !== "m" && /^[a-z][a-z0-9-]{0,31}$/.test(size)) {
      document.documentElement.setAttribute("data-size", size);
    }
  } catch (error) {
    /* storage unavailable: paint the defaults */
  }
  /* The desktop sidebar's collapsed state, the same kind of unscoped
   * hint (src/lib/sidebarState.ts, SIDEBAR_HINT_KEY): data-sidebar="collapsed"
   * on <html>, which the app reads at init so the sidebar is CREATED at its
   * final width (nothing paints from the attribute itself — #app is empty
   * until the bundle mounts). Below the drawer breakpoint the app ignores
   * the flag. */
  try {
    if (localStorage.getItem("bungalow.sidebar") === "collapsed") {
      document.documentElement.setAttribute("data-sidebar", "collapsed");
    }
  } catch (error) {
    /* storage unavailable: paint expanded */
  }
})();
