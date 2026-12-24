/**
 * App shell: the opening view, tab groups, detail mode and the state shown in the URL.
 * It owns no model data; main.js tells it what is loaded.
 */

const EXPERT_KEY = 'himorogi.detail';
const EXPERT_TABS = new Set(['stage', 'verify', 'dict']);
const GROUP_OF = {
  pipeline: 'convert', batch: 'convert', stage: 'convert',
  lint: 'check', verify: 'check', dict: 'check',
  motion: 'motion', springbone: 'springbone', display: 'display', export: 'export',
};
const GROUP_HOME = { convert: 'pipeline', check: 'lint' };

export function initShell({ switchTab, onLayoutChange }) {
  const $ = (id) => document.getElementById(id);
  const body = document.body;
  const start = $('start-view');
  const workspace = document.querySelector('.workspace');
  const status = $('intake-status');
  const gate = $('gate-report-container');
  const btnOpen = $('btn-open-start');
  const btnClose = $('btn-close-start');
  const chkExpert = $('chk-expert');
  const layout = $('select-layout');
  let currentTab = 'pipeline';

  function openStart() {
    start.hidden = false;
    workspace.inert = true;
    btnOpen.hidden = true;
    btnClose.hidden = body.dataset.model === 'none';
    $('status-slot-start').append(status);
  }

  function closeStart() {
    start.hidden = true;
    workspace.inert = false;
    btnOpen.hidden = false;
    $('status-slot-stage').append(status);
  }

  function setLayout(mode) {
    layout.value = mode;
    onLayoutChange(mode);
  }

  function setExpert(on) {
    body.toggleAttribute('data-expert', on);
    chkExpert.checked = on;
    try {
      if (on) localStorage.setItem(EXPERT_KEY, '1');
      else localStorage.removeItem(EXPERT_KEY);
    } catch {
      // Storage can be unavailable; the switch still works for this visit.
    }
    if (!on && EXPERT_TABS.has(currentTab)) switchTab(GROUP_HOME[GROUP_OF[currentTab]]);
  }

  function onTabSwitched(tab) {
    currentTab = tab;
    const group = GROUP_OF[tab];
    for (const btn of document.querySelectorAll('.tabs .ops-tab')) {
      const active = btn.dataset.group === group;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', String(active));
    }
    for (const row of document.querySelectorAll('[data-subtabs]')) {
      row.hidden = row.dataset.subtabs !== group;
    }
    document.querySelector('.panels').scrollTop = 0;
    const url = new URL(window.location.href);
    if (tab === 'pipeline') url.searchParams.delete('tab');
    else url.searchParams.set('tab', tab);
    window.history.replaceState(null, '', url);
  }

  btnOpen.addEventListener('click', openStart);
  btnClose.addEventListener('click', closeStart);
  chkExpert.addEventListener('change', () => setExpert(chkExpert.checked));

  return {
    openStart,
    closeStart,
    onTabSwitched,
    /** kind: none | vrm | gltf | pmx */
    setModel(kind, name = '') {
      body.dataset.model = kind;
      $('current-file').textContent = name;
      $('current-file').title = name;
      document.title = name ? `${name} - Himorogi` : 'Himorogi';
      $(kind === 'pmx' ? 'gate-slot-panel' : 'gate-slot-start').append(gate);
    },
    setAfter(hasAfter) {
      const was = body.dataset.after === 'yes';
      if (was === hasAfter) return;
      body.dataset.after = hasAfter ? 'yes' : 'no';
      setLayout(hasAfter ? 'split' : 'left');
    },
    restore() {
      let expert = false;
      try {
        expert = localStorage.getItem(EXPERT_KEY) === '1';
      } catch {
        // Same as above.
      }
      setExpert(expert);
      const tab = new URLSearchParams(window.location.search).get('tab');
      switchTab(tab && GROUP_OF[tab] && (expert || !EXPERT_TABS.has(tab)) ? tab : 'pipeline');
    },
  };
}
