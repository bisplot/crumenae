'use strict';
const one = (selector, root = document) => root.querySelector(selector);
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const theme = one('.nav-actions .icon-button');
theme.addEventListener('click', () => {
  const light = document.documentElement.dataset.theme !== 'light';
  document.documentElement.dataset.theme = light ? 'light' : 'dark';
  theme.setAttribute('aria-label', light ? 'Attiva tema scuro' : 'Attiva tema chiaro');
  theme.textContent = light ? '☾' : '☼';
});
const menu = one('.mobile-toggle');
const mobileNav = document.createElement('nav');
mobileNav.className = 'mobile-menu';
mobileNav.setAttribute('aria-label', 'Navigazione mobile');
mobileNav.hidden = true;
all('.nav-links a').forEach(link => {
  const item = link.cloneNode(true);
  item.addEventListener('click', () => { mobileNav.hidden = true; menu.setAttribute('aria-expanded', 'false'); });
  mobileNav.append(item);
});
one('.nav').append(mobileNav);
menu.addEventListener('click', () => {
  mobileNav.hidden = !mobileNav.hidden;
  menu.setAttribute('aria-expanded', String(!mobileNav.hidden));
  menu.setAttribute('aria-label', mobileNav.hidden ? 'Apri menu' : 'Chiudi menu');
});
all('.faq-item button').forEach(button => button.addEventListener('click', () => {
  const wasOpen = button.getAttribute('aria-expanded') === 'true';
  all('.faq-item button').forEach(b => { b.setAttribute('aria-expanded', 'false'); one('.faq-plus', b).classList.remove('open'); document.getElementById(b.getAttribute('aria-controls')).hidden = true; });
  if (!wasOpen) { button.setAttribute('aria-expanded', 'true'); one('.faq-plus', button).classList.add('open'); document.getElementById(button.getAttribute('aria-controls')).hidden = false; }
}));
const commands = [
  'git clone https://github.com/bplot/crumenae.git\ncd crumenae\npython3 -m crumenae',
  'git clone https://github.com/bplot/crumenae.git\ncd crumenae\npy -m crumenae',
  'git clone https://github.com/bplot/crumenae.git\ncd crumenae\npython3 -m crumenae demo'
].map(s => s.replace('github.com/bplot/', 'github.com/bisplot/'));
let selected = 0;
const tabs = all('.tabs button'), pre = one('.terminal-code pre'), copy = one('.terminal-code button');
function renderCommand() { pre.textContent = commands[selected].split('\n').map(line => '$ ' + line).join('\n'); tabs.forEach((tab, i) => { tab.classList.toggle('active', i === selected); tab.setAttribute('aria-selected', String(i === selected)); }); copy.textContent = 'Copia'; }
tabs.forEach((tab, i) => tab.addEventListener('click', () => { selected = i; renderCommand(); }));
copy.addEventListener('click', async () => {
  try { await navigator.clipboard.writeText(commands[selected]); copy.textContent = 'Copiato!'; setTimeout(() => { copy.textContent = 'Copia'; }, 2000); }
  catch { copy.textContent = 'Seleziona e copia il testo'; }
});
const explanations = [
  'La giacenza di fine anno è riferita alle 23:59:59 nel fuso Europe/Rome. Le fonti disponibili vengono indicate nel report.',
  'La riconciliazione confronta, quando disponibile, lo stato della blockchain con il saldo ricostruito dalle transazioni e segnala le differenze.',
  'Le credenziali possono essere conservate nel portachiavi di sistema con keyring opzionale oppure in un file locale. Proteggi il dispositivo e i backup.'
];
all('.hint').forEach((button, i) => {
  const tip = document.createElement('span'); tip.className = 'tooltip'; tip.role = 'tooltip'; tip.textContent = explanations[i]; tip.hidden = true; button.after(tip);
  button.addEventListener('click', () => { const show = tip.hidden; all('.tooltip').forEach(t => t.hidden = true); all('.hint').forEach(b => b.setAttribute('aria-expanded', 'false')); tip.hidden = !show; button.setAttribute('aria-expanded', String(show)); });
  button.addEventListener('blur', () => { tip.hidden = true; button.setAttribute('aria-expanded', 'false'); });
});
renderCommand();
