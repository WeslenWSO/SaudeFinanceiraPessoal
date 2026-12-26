/* Tema escuro (padrão) / claro. Carregado no <head>, antes do CSS, para não piscar. */
(function () {
  var raiz = document.documentElement;
  function salvo() {
    try { return localStorage.getItem('sf_tema') === 'light' ? 'light' : 'dark'; } catch (e) { return 'dark'; }
  }
  function aplicar(tema) { raiz.setAttribute('data-bs-theme', tema); }
  aplicar(salvo());

  // Impressão sempre em papel branco
  window.addEventListener('beforeprint', function () { aplicar('light'); });
  window.addEventListener('afterprint', function () { aplicar(salvo()); });

  // Textos e grades dos gráficos legíveis nos dois temas (Chart.js é carregado em cada tela)
  function coresGrafico(Chart) {
    if (!Chart || !Chart.defaults) return;
    var escuro = salvo() === 'dark';
    Chart.defaults.color = escuro ? '#b6c0cc' : '#475569';
    Chart.defaults.borderColor = escuro ? 'rgba(255,255,255,0.09)' : 'rgba(0,0,0,0.1)';
  }
  var chart = window.Chart;
  Object.defineProperty(window, 'Chart', {
    configurable: true,
    get: function () { return chart; },
    set: function (v) { chart = v; coresGrafico(v); }
  });

  document.addEventListener('DOMContentLoaded', function () {
    var botao = document.getElementById('tema-alternar');
    if (!botao) return;
    function rotulo() {
      var escuro = salvo() === 'dark';
      botao.querySelector('i').className = 'fas ' + (escuro ? 'fa-sun' : 'fa-moon') + ' smart-nav-icon';
      botao.querySelector('span').textContent = escuro ? 'Tema claro' : 'Tema escuro';
    }
    rotulo();
    botao.addEventListener('click', function () {
      try { localStorage.setItem('sf_tema', salvo() === 'dark' ? 'light' : 'dark'); } catch (e) { return; }
      aplicar(salvo());
      rotulo();
      if (chart) location.reload();
    });
  });
})();
