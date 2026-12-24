(function(){'use strict';
var list=document.querySelector('.mp-match-list');
if(list){var rows=[].slice.call(list.querySelectorAll('[data-match-row]')),threshold=0,league='all',search='';var note=document.getElementById('mp-filter-note');
function applyFilters(){var hidden=0;rows.forEach(function(row){var confidence=Number(row.dataset.conf)||0;var inLeague=league==='all'||row.dataset.league===league;var inSearch=!search||row.dataset.search.indexOf(search)>=0;var visible=inLeague&&inSearch&&confidence>=threshold;row.hidden=!visible;if(inLeague&&inSearch&&confidence<threshold)hidden++});list.querySelectorAll('[data-league-section]').forEach(function(section){section.hidden=!section.querySelector('[data-match-row]:not([hidden])')});if(note){note.hidden=!hidden;note.textContent=hidden+' lower-confidence pick'+(hidden===1?'':'s')+' hidden by this threshold.'}}
var searchInput=document.getElementById('mp-search-input');if(searchInput)searchInput.addEventListener('input',function(){search=searchInput.value.trim().toLowerCase();applyFilters()});var conf=document.getElementById('mp-confidence-filter');if(conf){conf.addEventListener('click',function(event){var button=event.target.closest('[data-min]');if(!button)return;conf.querySelectorAll('[data-min]').forEach(function(item){item.classList.toggle('is-active',item===button)});threshold=Number(button.dataset.min)||0;applyFilters()})}
function chooseLeague(value){league=value;document.querySelectorAll('[data-league-filter]').forEach(function(button){button.classList.toggle('is-active',button.dataset.leagueFilter===value)});applyFilters()}document.querySelectorAll('[data-league-filter]').forEach(function(button){button.addEventListener('click',function(){chooseLeague(button.dataset.leagueFilter);var details=button.closest('details');if(details)details.open=false})});var leagueSearch=document.getElementById('mp-league-search');if(leagueSearch)leagueSearch.addEventListener('input',function(){var query=leagueSearch.value.trim().toLowerCase();document.querySelectorAll('.mp-league-options button').forEach(function(button){button.hidden=button.textContent.toLowerCase().indexOf(query)<0})});applyFilters()}
var drawer=document.createElement('aside');drawer.className='mp-acca-drawer';drawer.hidden=true;drawer.setAttribute('aria-label','Accumulator slip');drawer.innerHTML='<div class="mp-acca-head"><button type="button" class="mp-acca-expand" aria-expanded="false"><strong><span class="mp-acca-count">0 Picks</span> · <span class="mp-acca-compact-odds">—</span> Odds · <span class="mp-acca-compact-prob">—</span></strong></button><button type="button" data-acca-clear aria-label="Clear slip">Clear</button></div><div class="mp-acca-items"></div><div class="mp-acca-summary"><span>Combined probability<strong class="mp-combined-prob">—</strong></span><span>Combined fair odds<strong class="mp-combined-odds">—</strong></span></div><div class="mp-acca-actions"><button type="button" data-acca-copy>Copy Slip</button><button type="button" data-acca-clear>Clear picks</button></div>';document.body.appendChild(drawer);var selections=new Map(),badge=document.getElementById('mp-acca-badge');
function syncButtons(){document.querySelectorAll('[data-acca-item]').forEach(function(card){if(!card.dataset.accaId)return;var selected=selections.has(card.dataset.accaId);card.querySelectorAll('[data-acca-toggle]').forEach(function(button){button.classList.toggle('is-selected',selected);button.setAttribute('aria-pressed',selected?'true':'false');if(button.classList.contains('mp-add-button'))button.textContent=selected?'✓ Added':' + Add to Acca';else button.textContent=selected?'✓ Added':'+ Acca'})})}
function renderSlip(){var items=drawer.querySelector('.mp-acca-items'),probability=1;items.innerHTML='';selections.forEach(function(item,id){probability*=item.prob/100;var node=document.createElement('div');node.className='mp-acca-item';node.innerHTML='<span><b></b><small></small></span><button class="mp-acca-remove" type="button" aria-label="Remove pick">×</button>';node.querySelector('b').textContent=item.match;node.querySelector('small').textContent=item.pick+' · '+item.prob+'%';node.querySelector('button').addEventListener('click',function(){selections.delete(id);syncButtons();renderSlip()});items.appendChild(node)});drawer.hidden=selections.size===0;var combinedProb=selections.size?(probability*100).toFixed(2)+'%':'—',combinedOdds=selections.size?(1/probability).toFixed(2):'—';drawer.querySelector('.mp-acca-count').textContent=selections.size+' Picks';drawer.querySelector('.mp-combined-prob').textContent=combinedProb;drawer.querySelector('.mp-combined-odds').textContent=combinedOdds;drawer.querySelector('.mp-acca-compact-odds').textContent=combinedOdds;drawer.querySelector('.mp-acca-compact-prob').textContent=combinedProb;if(badge){badge.hidden=!selections.size;badge.textContent=selections.size}}
document.addEventListener('click',function(event){var button=event.target.closest('[data-acca-toggle]');if(!button)return;var card=button.closest('[data-acca-item]');if(!card)return;var id=card.dataset.accaId;if(selections.has(id)){selections.delete(id)}else{var probability=Number(card.dataset.prob);if(!probability||probability>100)return;selections.set(id,{match:card.dataset.match,pick:card.dataset.pick,prob:probability,odds:Number(card.dataset.odds)||100/probability})}syncButtons();renderSlip()});drawer.addEventListener('click',function(event){if(event.target.closest('.mp-acca-expand')){drawer.classList.toggle('is-expanded');event.target.closest('.mp-acca-expand').setAttribute('aria-expanded',drawer.classList.contains('is-expanded')?'true':'false')}if(event.target.closest('[data-acca-clear]')){selections.clear();syncButtons();renderSlip()}});drawer.querySelector('[data-acca-copy]').addEventListener('click',function(){var content='MatchPro Acca\n'+Array.from(selections.values()).map(function(item,index){return(index+1)+'. '+item.match+' — '+item.pick+' ('+item.prob+'%)'}).join('\n')+'\nCombined probability: '+drawer.querySelector('.mp-combined-prob').textContent+'\nFair odds: '+drawer.querySelector('.mp-combined-odds').textContent;var button=drawer.querySelector('[data-acca-copy]');if(navigator.clipboard&&navigator.clipboard.writeText)navigator.clipboard.writeText(content).then(function(){button.textContent='Copied!';setTimeout(function(){button.textContent='Copy Slip'},1400)});else{var field=document.createElement('textarea');field.value=content;document.body.appendChild(field);field.select();document.execCommand('copy');field.remove();button.textContent='Copied!';setTimeout(function(){button.textContent='Copy Slip'},1400)}});
})();

/* Live scores on tip rows: rows for matches that have kicked off ask
   /api/live-tips.json every minute (while the tab is visible) and show
   "LIVE 1–2" or "FT 2–0 · Won". Stops once every tracked match is final. */
(function () {
  var url = document.body.getAttribute('data-live-url');
  if (!url || !window.fetch) return;
  var rows = [].slice.call(document.querySelectorAll('[data-tip][data-state="live"], [data-tip][data-state="started"]'));
  if (!rows.length) return;
  var WORDS = { won: 'Won', lost: 'Lost', void: 'Void', winning: 'winning', losing: 'losing', level: 'level' };

  function statusFor(row) {
    var el = row.querySelector('[data-live-status]');
    if (!el) {
      el = document.createElement('span');
      el.className = 'mp-row-status';
      el.setAttribute('data-live-status', '');
      var top = row.querySelector('.mp-match-top');
      if (top) top.appendChild(el);
    }
    return el;
  }

  function poll() {
    if (document.hidden || !rows.length) return;
    var qs = rows.map(function (r) { return 'tip=' + encodeURIComponent(r.getAttribute('data-tip')); }).join('&');
    fetch(url + '?' + qs, { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !data.tips) return;
        rows = rows.filter(function (row) {
          var t = data.tips[row.getAttribute('data-tip')];
          if (!t || !t.score) return true;
          var el = statusFor(row);
          var tight = row.classList.contains('ml-row');   // score only: the column is narrow
          el.classList.remove('is-won', 'is-lost', 'is-winning', 'is-losing');
          if (t.final) {
            el.textContent = 'FT ' + t.score + (WORDS[t.state] && !tight ? ' · ' + WORDS[t.state] : '');
            if (t.state === 'won' || t.state === 'lost') el.classList.add('is-' + t.state);
            return false;
          }
          el.textContent = 'LIVE ' + t.score + (t.minute && !tight ? ' · ' + t.minute + "'" : '');
          if (t.state === 'winning' || t.state === 'losing') el.classList.add('is-' + t.state);
          return true;
        });
        if (!rows.length) clearInterval(timer);
      })
      .catch(function () {});
  }

  var timer = setInterval(poll, 60000);
  poll();
})();

/* Background upkeep: one quiet ping per browser every 10 minutes lets the
   server refresh bookmaker prices and re-check held-back tips between its
   scheduled runs (the server itself does real work at most every 30 min). */
(function () {
  var url = document.body && document.body.getAttribute('data-tick-url');
  if (!url || !window.fetch) return;
  try {
    var last = +(sessionStorage.getItem('mp-tick') || 0);
    if (Date.now() - last < 600000) return;
    sessionStorage.setItem('mp-tick', String(Date.now()));
  } catch (e) {}
  setTimeout(function () {
    fetch(url, { credentials: 'same-origin', keepalive: true }).catch(function () {});
  }, 3000);
})();

// Risk level filter: hide other levels, then cards and leagues left empty.
(function () {
  var bar = document.querySelector("[data-level-filter]");
  if (!bar) return;
  bar.addEventListener("click", function (event) {
    var button = event.target.closest("[data-level-btn]");
    if (!button) return;
    var level = button.getAttribute("data-level-btn");
    bar.querySelectorAll("button").forEach(function (b) { b.classList.toggle("is-active", b === button); });
    document.querySelectorAll("[data-match-row]").forEach(function (card) {
      var shown = 0;
      card.querySelectorAll("[data-level]").forEach(function (row) {
        row.hidden = level !== "all" && row.getAttribute("data-level") !== level;
        if (!row.hidden) shown += 1;
      });
      card.hidden = !shown;
      // "Top pick" and "+Value" describe the low / main tips, not the others.
      card.setAttribute("data-view", level);
    });
    var others = document.querySelector("[data-others]");
    if (others) others.hidden = level !== "all";
    document.querySelectorAll("[data-match-section]").forEach(function (section) {
      section.hidden = !section.querySelector("[data-match-row]:not([hidden])");
    });
  });
})();
