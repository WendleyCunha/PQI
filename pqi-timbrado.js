/* [v9.0] PQI · timbrado da empresa nos PDFs (processo, IT, fluxograma, ata de reunião)
   Ajustes › Timbrado liga/desliga. Ligado: cabeçalho (imagem) no alto da 1ª página, rodapé (imagem) em todas
   as páginas e as cores da empresa. Desligado: o PDF sai no modelo genérico de sempre. */
(function () {
  var cache = null, quando = 0;
  function carregar(forcar) {
    if (!forcar && cache && Date.now() - quando < 60000) return Promise.resolve(cache);
    return fetch("/api/fluxo/timbrado", { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (t) {
        t = t || { ativo: false };
        if (!t.ativo || !t.rodape) return t;
        // proporção do rodapé: reserva o espaço dele em todas as páginas (o rodapé fica fixo no pé da folha)
        return new Promise(function (ok) { var im = new Image(); im.onload = function () { t._rr = im.naturalHeight / Math.max(1, im.naturalWidth); ok(t); };
          im.onerror = function () { ok(t); }; im.src = t.rodape; });
      })
      .then(function (t) { cache = t; quando = Date.now(); return cache; })
      .catch(function () { return { ativo: false }; });
  }
  function css(t, retrato) {
    var c1 = t.cor1 || "#1B2436", c2 = t.cor2 || "#C9A227";
    return "@page{size:A4" + (retrato ? "" : " landscape") + ";margin:6mm 0 0 0}" +
      "html,body{-webkit-print-color-adjust:exact;print-color-adjust:exact}" +
      "body{margin:0} table.tb-pg{width:100%;border-collapse:collapse;border:0} table.tb-pg>tbody>tr>td,table.tb-pg>tfoot>tr>td{padding:0;border:0;background:none}" +
      ".tb-cab{display:block;width:100%;height:auto;margin:-6mm 0 4mm 0} .tb-rod{position:fixed;left:0;right:0;bottom:0;width:100%;height:auto;display:block}" +
      ".tb-pg>tfoot .tb-esp{height:" + Math.ceil((retrato ? 210 : 297) * (t._rr || 0.09) + 4) + "mm}" +
      ".tb-corpo{padding:0 14mm}" +
      "h1{color:" + c1 + "} h2{color:" + c1 + ";border-bottom:2px solid " + c2 + "!important}" +
      "th{background:" + c1 + "!important;color:#fff!important;border-color:" + c1 + "!important}" +
      ".faixa{background:" + c1 + "!important;border-bottom-color:" + c2 + "!important} .faixa .sob{color:" + c2 + "!important}" +
      "h3,.caixa b,.t td b{color:" + c1 + "!important} .caixa{border-left-color:" + c2 + "!important}" +
      ".tb-cod{display:inline-block;background:" + c1 + ";color:" + c2 + ";font-weight:700;padding:2px 8px;border-radius:4px}";
  }
  /* envolve o corpo (html) com o timbrado: rodapé repete em todas as páginas (tfoot), cabeçalho só na 1ª */
  function corpo(t, html) {
    return (t.rodape ? '<img class="tb-rod" src="' + t.rodape + '" alt="">' : "") +
      '<table class="tb-pg">' + (t.rodape ? '<tfoot><tr><td><div class="tb-esp"></div></td></tr></tfoot>' : "") +
      '<tbody><tr><td>' + (t.cabecalho ? '<img class="tb-cab" src="' + t.cabecalho + '" alt="">' : "") + '<div class="tb-corpo">' + html + "</div></td></tr></tbody></table>";
  }
  window.PQI_TIMBRADO = { carregar: carregar, css: css, corpo: corpo, limpar: function () { cache = null; } };
})();
