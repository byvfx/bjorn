/* Mermaid in the site's palette.

   Material loads Mermaid itself the first time a page has a diagram, and colours
   flowcharts, sequence, class, state and ER diagrams from the --md-mermaid-*
   variables that extra.css sets. This script gives Mermaid the same palette as its
   own "base" theme, so the diagram kinds Material's stylesheet does not reach are
   coloured too. Those kinds keep the colours of the scheme the page loaded in until
   the next page load; the ones Material styles follow the scheme switch at once.

   The colours are read from the --bj-* tokens (stylesheets/tokens.css). The hex
   values below are only what is used if a token is missing. */
(function () {
  var FALLBACK = {
    dark: {
      bg: "#0F1114",
      surface: "#181B20",
      "surface-raised": "#20242B",
      border: "#2A2F37",
      text: "#E9ECEF",
      "text-muted": "#8D96A3",
      accent: "#E08D4F",
      ink: "#0F1114",
      ok: "#6FAE8B",
      warn: "#D9B45B",
      error: "#D97373",
      info: "#7C9FD9",
    },
    light: {
      bg: "#F6F5F2",
      surface: "#ECEAE5",
      "surface-raised": "#FFFFFF",
      border: "#CFCBC3",
      text: "#16181C",
      "text-muted": "#565D68",
      accent: "#A8501A",
      ink: "#FFFFFF",
      ok: "#24704F",
      warn: "#86600F",
      error: "#9B2E2E",
      info: "#24588C",
    },
  };
  /* Mermaid's base theme works its shades out from hex colours only. */
  var HEX = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;

  function themeVariables() {
    var body = document.body;
    var dark = (body.getAttribute("data-md-color-scheme") || "slate") !== "default";
    var style = window.getComputedStyle(body);
    var fallback = dark ? FALLBACK.dark : FALLBACK.light;
    function token(name) {
      var value = style.getPropertyValue("--bj-" + name).trim();
      return HEX.test(value) ? value : fallback[name];
    }
    var bg = token("bg");
    var surface = token("surface");
    var raised = token("surface-raised");
    var border = token("border");
    var text = token("text");
    var muted = token("text-muted");
    var accent = token("accent");
    var vars = {
      darkMode: dark,
      background: bg,
      primaryColor: raised,
      primaryTextColor: text,
      primaryBorderColor: muted,
      secondaryColor: surface,
      secondaryTextColor: text,
      secondaryBorderColor: border,
      tertiaryColor: bg,
      tertiaryTextColor: text,
      tertiaryBorderColor: border,
      lineColor: accent,
      textColor: text,
      mainBkg: raised,
      nodeBorder: muted,
      nodeTextColor: text,
      clusterBkg: surface,
      clusterBorder: border,
      titleColor: text,
      edgeLabelBackground: bg,
      noteBkgColor: surface,
      noteTextColor: text,
      noteBorderColor: border,
      /* A pie's slices have to differ: the accent, then the four status colours. */
      pie1: accent,
      pie2: token("info"),
      pie3: token("ok"),
      pie4: token("warn"),
      pie5: token("error"),
      pie6: muted,
      pieOpacity: "1",
      pieStrokeColor: bg,
      pieOuterStrokeColor: border,
      pieSectionTextColor: token("ink"),
      pieTitleTextColor: text,
      pieLegendTextColor: text,
    };
    var font = style.getPropertyValue("--bj-font-sans").trim();
    if (font) vars.fontFamily = font;
    return vars;
  }

  /* Wrap mermaid.initialize so that whoever calls it gets the palette as well. */
  function adopt(mermaid) {
    if (!mermaid || typeof mermaid.initialize !== "function") return false;
    if (mermaid.bjThemed) return true;
    var initialize = mermaid.initialize;
    mermaid.initialize = function (config) {
      var themed = {};
      for (var key in config) themed[key] = config[key];
      themed.theme = "base";
      themed.themeVariables = themeVariables();
      return initialize.call(this, themed);
    };
    mermaid.bjThemed = true;
    return true;
  }

  if (adopt(window.mermaid)) return;

  /* Material adds the Mermaid script when it meets the first diagram, and calls
     initialize from that script's load handler. A capturing listener on the
     document hears the same load event first. */
  document.addEventListener("load", function onLoad(event) {
    var target = event.target;
    if (target && target.nodeName === "SCRIPT" && adopt(window.mermaid)) {
      document.removeEventListener("load", onLoad, true);
    }
  }, true);
})();
