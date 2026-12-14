const node = document.getElementById('app');
try {
  const ui = await import('/static/ui.js');
  const css = document.createElement('link');
  css.rel = 'stylesheet';
  css.href = '/static/ui.css';
  document.head.append(css);
  ui.mount(node);
  window.JianweiUI = ui;
} catch {
  // Source-only Python installs can still use the bundled workbench.
}
const controller = document.createElement('script');
controller.src = '/static/lite.js';
document.body.append(controller);
