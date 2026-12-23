/*
 * 管理端移动页面：这是实际数据页面，不是画布演示稿。
 * 桌面端继续使用原管理界面；小屏幕下由本文件把现有接口数据渲染成卡片。
 */
(function () {
  'use strict';

  var root = document.getElementById('mobile-admin-live');
  if (!root) return;

  var media = window.matchMedia('(max-width: 768px)');
  var bell = document.getElementById('bell-container');
  var bellHome = bell ? bell.parentNode : null;
  var bellNext = bell ? bell.nextSibling : null;
  var searchTimer = null;
  var examSearchTimer = null;
  var mobileExamRecords = [];
  var state = {
    tab: 'records',
    recordCompanyOpen: false,
    recordFiltersOpen: false,
    recordStatus: 'all',
    recordOutcome: '',
    recordRegions: [],
    recordJob: '',
    recordTeam: '',
    downloadOpen: false,
    composing: { record: false, exam: false, pending: false },
    examCompanyOpen: false,
    examFiltersOpen: false,
    examHistoryId: null,
    pendingQuery: '',
    pendingCompanyOpen: false,
    pendingCompany: '',
    settingsView: 'home',
    settings: {
      config: null,
      subjects: null,
      admins: null,
      notice: '',
      error: '',
      busy: false,
      adminEditor: null,
      cleanupStart: '',
      cleanupEnd: '',
      cleanupPreview: null,
      cleanupResult: null,
      profileName: '',
      profileLoaded: false
    }
  };

  function isMobile() { return media.matches; }
  function isPrimaryAdmin() { return typeof currentAdminUsername !== 'undefined' && currentAdminUsername === 'admin'; }
  function esc(value) {
    if (typeof window.escapeHtml === 'function') return window.escapeHtml(String(value == null ? '' : value));
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (m) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m];
    });
  }
  function jsArg(value) {
    return JSON.stringify(value == null ? '' : String(value)).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function icon(name) {
    var icons = {
      search: '<svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="6"></circle><path d="m16 16 4 4"></path></svg>',
      down: '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"></path></svg>',
      filter: '<svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h10M4 18h6"></path><circle cx="17" cy="12" r="2"></circle><circle cx="13" cy="18" r="2"></circle></svg>',
      download: '<svg viewBox="0 0 24 24"><path d="M12 3v12"></path><path d="m7 10 5 5 5-5"></path><path d="M5 21h14"></path></svg>',
      records: '<svg viewBox="0 0 24 24"><path d="M4 5h16v14H4z"></path><path d="M8 9h8M8 13h5"></path></svg>',
      exam: '<svg viewBox="0 0 24 24"><rect x="5" y="3" width="14" height="18" rx="2"></rect><path d="M8 8h8M8 12h8M8 16h5"></path></svg>',
      users: '<svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="3"></circle><path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"></path><path d="M17 10a3 3 0 1 0-1.2-5.7M17 14c2.2.2 4 2.3 4 4.7"></path></svg>',
      settings: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.1 2.1-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.5v.2h-3v-.2a1.7 1.7 0 0 0-1-1.5 1.7 1.7 0 0 0-1.9.3l-.1.1-2.1-2.1.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.5-1H5.3v-3h.2a1.7 1.7 0 0 0 1.5-1 1.7 1.7 0 0 0-.3-1.9l-.1-.1 2.1-2.1.1.1a1.7 1.7 0 0 0 1.9.3 1.7 1.7 0 0 0 1-1.5v-.2h3v.2a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1 2.1 2.1-.1.1a1.7 1.7 0 0 0-.3 1.9 1.7 1.7 0 0 0 1.5 1h.2v3h-.2a1.7 1.7 0 0 0-1.5 1Z"></path></svg>',
      logout: '<svg viewBox="0 0 24 24"><path d="M10 17l5-5-5-5"></path><path d="M15 12H3"></path><path d="M21 19V5a2 2 0 0 0-2-2h-7"></path></svg>',
      arrow: '<svg viewBox="0 0 24 24"><path d="m9 18 6-6-6-6"></path></svg>'
    };
    return icons[name] || '';
  }
  function getArray(name) {
    try { return Array.isArray(window[name]) ? window[name] : []; } catch (e) { return []; }
  }
  function getGlobalArray(identifier) {
    try {
      if (identifier === 'records') return typeof lastFilteredRecords !== 'undefined' && Array.isArray(lastFilteredRecords) ? lastFilteredRecords : [];
      if (identifier === 'users') return typeof filteredUsersList !== 'undefined' && Array.isArray(filteredUsersList) ? filteredUsersList : [];
    } catch (e) { /* page has not finished initialising yet */ }
    return [];
  }
  function isToday(value) {
    if (!value) return false;
    var date = new Date();
    var key = date.getFullYear() + '-' + String(date.getMonth() + 1).padStart(2, '0') + '-' + String(date.getDate()).padStart(2, '0');
    return String(value).slice(0, 10) === key;
  }
  function displayTime(value) {
    try { return typeof window.formatTime === 'function' ? window.formatTime(value) : String(value || '--'); } catch (e) { return String(value || '--'); }
  }
  function displayDateTime(value) {
    try { return typeof window.formatDateTime === 'function' ? window.formatDateTime(value) : String(value || '--'); } catch (e) { return String(value || '--'); }
  }
  function photoUrl(path) {
    if (!path) return '';
    var url = '/' + String(path).replace(/\\/g, '/').replace(/^\/+/, '');
    return url.startsWith('/uploads/') ? url + '?token=' + encodeURIComponent(authToken()) : '';
  }
  function recordPhotoGroups(value) {
    try {
      var groups = JSON.parse(value || '{}');
      return { welder: Array.isArray(groups['1']) ? groups['1'] : [], special: Array.isArray(groups['2']) ? groups['2'] : [] };
    } catch (e) { return { welder: [], special: [] }; }
  }
  function authToken() { return sessionStorage.getItem('token') || localStorage.getItem('token') || ''; }
  function recordPhotoGallery(record) {
    var groups = recordPhotoGroups(record.site_photo_paths);
    var slots = [
      ['大头照', record.photo_path ? [photoUrl(record.photo_path)] : []],
      ['焊工证', groups.welder.map(photoUrl)],
      ['特种作业人员证', groups.special.map(photoUrl)],
      ['身份证', record.id_card ? ['/uploads/idcards/' + encodeURIComponent(record.id_card) + '.png?token=' + encodeURIComponent(authToken())] : []]
    ];
    return '<div class="record-photo-gallery">' + slots.map(function (slot) {
      var photoList = encodeURIComponent(JSON.stringify(slot[1]));
      var images = slot[1].length ? slot[1].map(function (url, index) { return '<button type="button" data-photo-list="' + photoList + '" data-photo-index="' + index + '" onclick="zoomImageFromButton(this)"><img src="' + esc(url) + '" alt="' + esc(slot[0]) + '" onerror="this.closest(\'button\').remove()"></button>'; }).join('') : '<span>暂无</span>';
      return '<div class="record-photo-slot"><small>' + esc(slot[0]) + '</small><div>' + images + '</div></div>';
    }).join('') + '</div>';
  }
  function initials(value) { return String(value || '?').trim().slice(0, 1) || '?'; }
  function selectedRecord(id) {
    try { return typeof selectedRecordsMap !== 'undefined' && selectedRecordsMap.has(id); } catch (e) { return false; }
  }
  function recordsForMobile() {
    var list = getGlobalArray('records').slice();
    list.sort(function (a, b) {
      if ((a.is_gate_downloaded || 0) !== (b.is_gate_downloaded || 0)) return (a.is_gate_downloaded || 0) - (b.is_gate_downloaded || 0);
      return new Date(String(b.created_at || '').replace(' ', 'T')) - new Date(String(a.created_at || '').replace(' ', 'T'));
    });
    if (state.recordStatus === 'today') list = list.filter(function (r) { return isToday(r.created_at); });
    if (state.recordStatus === 'pending') list = list.filter(function (r) { return Number(r.is_gate_downloaded) !== 1; });
    if (state.recordStatus === 'downloaded') list = list.filter(function (r) { return Number(r.is_gate_downloaded) === 1; });
    if (state.recordJob) list = list.filter(function (r) { return String(r.job || '').trim() === state.recordJob; });
    if (state.recordTeam) list = list.filter(function (r) { return String(r.team || '').trim() === state.recordTeam; });
    return list;
  }
  function rootHeader() {
    return '<header class="app-top">' +
      '<div class="status-row"><span>管理端</span><span>焊工考试平台</span></div>' +
      '<div class="top-row"><div><h1 class="app-title">焊工考试平台</h1><p class="app-subtitle">人员记录、注册管理与考试信息</p></div><div id="mobile-live-bell-slot" class="bell-slot"></div></div>' +
      '</header>';
  }
  function recordPanel() {
    var records = recordsForMobile();
    var allRecordsSelected = records.length > 0 && records.every(function (record) { return selectedRecord(record.id); });
    var total = 0;
    var pending = 0;
    try { total = typeof recordsTotal !== 'undefined' ? recordsTotal : records.length; } catch (e) { total = records.length; }
    pending = records.filter(function (r) { return Number(r.is_gate_downloaded) !== 1; }).length;
    var companies = [];
    try { companies = typeof recordsAllCompanies !== 'undefined' && Array.isArray(recordsAllCompanies) ? recordsAllCompanies : []; } catch (e) { companies = []; }
    var companyButtons = [''].concat(companies).map(function (company) {
      return '<button type="button" onclick="mobileAdminSelectRecordCompany(' + jsArg(company) + ')">' + esc(company || '全部培训单位') + '</button>';
    }).join('');
    var query = '';
    try { query = typeof filterName !== 'undefined' ? filterName : ''; } catch (e) { query = ''; }
    var selectedCompany = '';
    try { selectedCompany = typeof filterCompany !== 'undefined' ? filterCompany : ''; } catch (e) { selectedCompany = ''; }
    var status = function (key, text) { return '<button type="button" class="filter-option ' + (state.recordStatus === key ? 'is-selected' : '') + '" onclick="mobileAdminSetRecordStatus(\'' + key + '\')">' + text + '</button>'; };
    var outcome = function (key, text) { return '<button type="button" class="filter-option ' + (state.recordOutcome === key ? 'is-selected' : '') + '" onclick="mobileAdminSetRecordOutcome(\'' + key + '\')">' + text + '</button>'; };
    try { if (typeof filterRegions !== 'undefined' && Array.isArray(filterRegions)) state.recordRegions = filterRegions.slice(); } catch (e) { /* PC 端未初始化 */ }
    try { if (typeof filterJob !== 'undefined') state.recordJob = filterJob || ''; } catch (e) {}
    try { if (typeof filterTeam !== 'undefined') state.recordTeam = filterTeam || ''; } catch (e) {}
    var regionButton = function (region, text) {
      var selected = region === '__all__' ? state.recordRegions.length === 0 : state.recordRegions.indexOf(region) !== -1;
      var onclick = region === '__all__' ? 'mobileAdminClearRecordRegionFilter()' : 'mobileAdminToggleRecordRegion(' + jsArg(region) + ')';
      return '<button type="button" class="filter-option ' + (selected ? 'is-selected' : '') + '" onclick="' + onclick + '">' + esc(text) + '</button>';
    };
    var regionButtons = '';
    try {
      var regionList = typeof systemRegions !== 'undefined' && Array.isArray(systemRegions) ? systemRegions : [];
      regionButtons = regionList.map(function (rg) { return regionButton(rg, rg); }).join('');
    } catch (e) { regionButtons = ''; }

    var jobsList = [];
    try { jobsList = typeof configuredJobs !== 'undefined' && Array.isArray(configuredJobs) ? configuredJobs : []; } catch (e) { jobsList = []; }
    var jobSelectOptions = ['<option value="">全部岗位</option>'].concat(jobsList.map(function (j) {
      return '<option value="' + esc(j) + '"' + (state.recordJob === j ? ' selected' : '') + '>' + esc(j) + '</option>';
    })).join('');

    var teamsList = [];
    try { teamsList = typeof recordsAllTeams !== 'undefined' && Array.isArray(recordsAllTeams) ? recordsAllTeams : []; } catch (e) { teamsList = []; }
    var teamSelectOptions = ['<option value="">全部班组</option>'].concat(teamsList.map(function (t) {
      return '<option value="' + esc(t) + '"' + (state.recordTeam === t ? ' selected' : '') + '>' + esc(t) + '</option>';
    })).join('');
    return '<section class="tab-panel ' + (state.tab === 'records' ? 'is-active' : '') + '" data-panel="records">' +
      '<div class="summary-grid"><article class="summary-card primary"><div class="summary-label">培训记录</div><div class="summary-value">' + total + '</div><div class="summary-note">完整保留历史培训</div></article><article class="summary-card"><div class="summary-label">本页待下载</div><div class="summary-value">' + pending + '</div><div class="summary-note">默认已勾选，可逐个调整</div></article></div>' +
      '<div class="page-toolbar"><div class="company-combobox"><span class="search-glyph">' + icon('search') + '</span>' +
        '<input type="search" id="live-record-search" value="' + esc(query) + '" placeholder="姓名、单位、身份证、手机号" oncompositionstart="mobileAdminCompositionStart(\'record\')" oncompositionend="mobileAdminCompositionEnd(\'record\',this.value)" oninput="mobileAdminRecordSearch(this.value,event)">' +
        '<button class="company-toggle" type="button" aria-label="选择培训单位" onclick="mobileAdminToggleRecordCompany(event)">' + icon('down') + '</button>' +
        '<div class="company-options ' + (state.recordCompanyOpen ? 'is-open' : '') + '">' + companyButtons + '</div></div>' +
      '<button class="toolbar-btn" type="button" aria-label="筛选培训记录" onclick="mobileAdminToggleRecordFilters(event)">' + icon('filter') + '</button>' +
      '<div class="download-wrap"><button class="toolbar-btn" type="button" aria-label="下载所选人员" onclick="mobileAdminToggleDownload(event)">' + icon('download') + '</button>' +
        '<div class="download-chooser ' + (state.downloadOpen ? 'is-open' : '') + '"><h3>下载资料</h3><p>勾选人员后下载信息卡 PDF 或工人电子档案压缩包。</p><div class="download-options"><button type="button" onclick="mobileAdminExport(\'info_cards\')">下载信息卡</button><button type="button" onclick="mobileAdminExport(\'archives\')">下载工人档案 (PDF)</button></div></div></div></div>' +
      '<div class="filter-panel ' + (state.recordFiltersOpen ? 'is-open' : '') + '"><div class="filter-group"><span class="filter-group-label">下载状态</span><div class="filter-options">' + status('all', '全部') + status('pending', '未下载') + status('downloaded', '已下载') + status('today', '今日录入') + '</div></div>' +
        '<div class="filter-group"><span class="filter-group-label">人员状态</span><div class="filter-options">' + outcome('exited', '已退场') + outcome('qualified', '合格') + outcome('unqualified', '不合格') + '</div></div><div class="filter-group"><span class="filter-group-label">区域权限</span><div class="filter-options">' + regionButton('__all__', '全部区域') + regionButtons + '</div></div>' +
        '<div class="filter-group"><span class="filter-group-label">岗位筛选</span><select class="mobile-filter-select" id="mobile-live-filter-job" onchange="mobileAdminSelectRecordJob(this.value)">' + jobSelectOptions + '</select></div>' +
        '<div class="filter-group"><span class="filter-group-label">班组筛选</span><select class="mobile-filter-select" id="mobile-live-filter-team" onchange="mobileAdminSelectRecordTeam(this.value)">' + teamSelectOptions + '</select></div>' +
        '<div class="filter-panel-actions"><button type="button" onclick="mobileAdminClearRecordFilters()">重置</button><button type="button" class="apply-filter" onclick="mobileAdminToggleRecordFilters()">完成</button></div></div>' +
      '<div class="section-heading"><h3>' + esc(selectedCompany || '全部培训单位') + '</h3><span class="record-selection-summary">当前 ' + records.length + ' 人 <button class="small-action select-page-action" type="button" onclick="mobileAdminTogglePageRecords()">' + (allRecordsSelected ? '取消全选' : '全选本页') + '</button></span></div><div class="record-stack">' +
      (records.length ? records.map(recordCard).join('') : '<div class="empty-state">没有符合条件的培训记录</div>') + '</div>' + recordPager() + '</section>';
  }
  function recordCard(r) {
    var downloaded = Number(r.is_gate_downloaded) === 1;
    var checked = selectedRecord(r.id);
    var examCount = Number(r.welding_exam_count || 0);
    var isTerminated = Number(r.latest_welding_is_terminated || 0) === 1;
    var ndtAttemptCount = Number(r.latest_welding_ndt_attempt_count || 0);
    var examResult = r.latest_welding_exam_result === 'qualified'
      ? (r.latest_welding_ndt_status === 'pending' ? '合格·待探伤' : '合格')
      : (r.latest_welding_exam_result === 'unqualified' ? (examCount >= 2 || isTerminated ? '不合格' : '待补考') : '未考试');
    var ndtResult = r.latest_welding_exam_result !== 'qualified'
      ? '--'
      : (r.latest_welding_ndt_status === 'qualified'
          ? '探伤合格'
          : (r.latest_welding_ndt_status === 'unqualified'
              ? '探伤不合格'
              : (r.latest_welding_ndt_status === 'pending'
                  ? (ndtAttemptCount >= 1 ? '待探伤补考' : '待探伤')
                  : '无需探伤')));
    var certificateEligible = r.latest_welding_exam_result === 'qualified' && ['qualified', 'not_required'].indexOf(r.latest_welding_ndt_status) !== -1;
    var certificateAction = certificateEligible ? (r.certificate_path
      ? '<button class="small-action success-action" type="button" onclick="mobileAdminDownloadCertificate(' + Number(r.id) + ',' + jsArg(r.name) + ')">下载合格证</button>'
      : '<button class="small-action warning-action" type="button" onclick="mobileAdminIssueCertificate(' + Number(r.id) + ')">签发</button>') : '';
    var examAction = '';
    if (r.latest_welding_exam_result === 'qualified') {
      if (r.latest_welding_ndt_status === 'not_required') {
        examAction = '<button class="small-action success-action" type="button" disabled>外观合格</button>';
      } else if (r.latest_welding_ndt_status === 'qualified') {
        examAction = '<button class="small-action success-action" type="button" disabled>外观合格</button><button class="small-action success-action" type="button" disabled>探伤合格</button>';
      } else if (r.latest_welding_ndt_status === 'pending') {
        examAction = '<button class="small-action success-action" type="button" disabled>外观合格</button><button class="small-action" type="button" disabled>' + (ndtAttemptCount >= 1 ? '待探伤补考' : '待探伤') + '</button>';
      } else if (r.latest_welding_ndt_status === 'unqualified') {
        if (isTerminated) {
          examAction = '<button class="small-action success-action" type="button" disabled>外观合格</button><button class="small-action danger-action" type="button" disabled>探伤不合格</button>';
        } else {
          examAction = '<button class="small-action warning-action" type="button" onclick="startWeldingSkillExam(' + Number(r.id) + ')">实操补考</button><button class="small-action danger-action" type="button" disabled>探伤不合格</button>';
        }
      } else {
        examAction = '<button class="small-action success-action" type="button" disabled>外观合格</button>';
      }
    } else if (r.latest_welding_exam_result === 'unqualified') {
      if (examCount >= 2 || isTerminated) {
        examAction = '<button class="small-action danger-action" type="button" disabled>不合格</button>';
      } else {
        examAction = '<button class="small-action danger-action" type="button" onclick="startWeldingSkillExam(' + Number(r.id) + ')">补考</button>';
      }
    } else {
      examAction = '<button class="small-action danger-action" type="button" onclick="startWeldingSkillExam(' + Number(r.id) + ')">考试</button>';
    }

    var examDetailsHtml = '';
    if (r.latest_welding_exam_result === 'qualified') {
      examDetailsHtml += '<div><span>外观结果</span><strong style="color:var(--success-color,#10b981);">外观合格</strong></div>';
      if (r.latest_welding_ndt_status === 'qualified') {
        examDetailsHtml += '<div><span>探伤结果</span><strong style="color:var(--success-color,#10b981);">探伤合格</strong></div>';
      } else if (r.latest_welding_ndt_status === 'unqualified') {
        var ndtLabel = isTerminated ? '探伤不合格' : '探伤不合格（待实操补考）';
        examDetailsHtml += '<div><span>探伤结果</span><strong style="color:var(--danger-color,#ef4444);">' + esc(ndtLabel) + '</strong></div>';
      } else if (r.latest_welding_ndt_status === 'pending') {
        examDetailsHtml += '<div><span>探伤结果</span><strong style="color:var(--warning-color,#f59e0b);">' + (ndtAttemptCount >= 1 ? '待探伤补考' : '待探伤') + '</strong></div>';
      }
    } else if (r.latest_welding_exam_result === 'unqualified') {
      examDetailsHtml += '<div><span>考试结果</span><strong style="color:var(--danger-color,#ef4444);">不合格</strong></div>';
    } else {
      examDetailsHtml += '<div><span>考试结果</span><strong>未考试</strong></div>';
    }
    if (r.latest_welding_cancel_reason) {
      examDetailsHtml += '<div><span>放弃补考理由</span><strong style="color:var(--danger-color,#ef4444);">' + esc(r.latest_welding_cancel_reason) + '</strong></div>';
    }
    var theoryScore = r.latest_exam_score;
    var hasTheory = theoryScore !== null && theoryScore !== undefined;
    var theoryLabel = '未考理论';
    var theoryStyle = '';
    if (hasTheory) {
      if (Number(r.is_exam_signed) === 1 && Number(r.is_exam_passed) === 1) {
        theoryLabel = '合格(' + theoryScore + '分·已签)';
        theoryStyle = ' style="color:var(--success-color,#10b981);"';
      } else if (Number(r.is_exam_passed) === 1) {
        theoryLabel = '合格(' + theoryScore + '分·待签)';
        theoryStyle = ' style="color:var(--warning-color,#f59e0b);"';
      } else {
        theoryLabel = '未通过(' + theoryScore + '分)';
        theoryStyle = ' style="color:var(--danger-color,#ef4444);"';
      }
    }
    examDetailsHtml += '<div><span>理论考试</span><strong' + theoryStyle + '>' + esc(theoryLabel) + '</strong></div>';

    return '<article class="record-card ' + (downloaded ? 'is-downloaded' : '') + ' ' + (checked ? 'is-selected' : '') + '"><div class="record-head"><input class="record-select" type="checkbox" ' + (checked ? 'checked' : '') + ' aria-label="选择' + esc(r.name) + '" onchange="mobileAdminToggleRecord(' + Number(r.id) + ',this.checked)"><div class="person-line"><div class="person"><div class="avatar">' + esc(initials(r.name)) + '</div><div><div class="person-name">' + esc(r.name) + '</div><div class="person-meta">' + esc(r.gender || '--') + ' · ' + esc(r.age || '--') + '岁</div></div></div><span class="state-pill ' + (downloaded ? '' : 'warning') + '">' + (downloaded ? '已下载' : '待下载') + '</span></div></div>' +
      recordPhotoGallery(r) +
      '<div class="record-details"><div><span>身份证号</span><strong>' + esc(r.id_card || '--') + '</strong></div><div><span>联系电话</span><strong>' + esc(r.phone || '--') + '</strong></div><div><span>培训单位</span><strong>' + esc(r.company || '--') + '</strong></div><div><span>岗位 / 区域</span><strong>' + esc(r.job || '--') + ' · ' + esc(r.region_auth || '--') + '</strong></div><div><span>班组</span><strong>' + esc(r.team || '--') + '</strong></div><div><span>考试项目</span><strong>' + esc(r.exam_project || '--') + '</strong></div><div><span>证件作业项</span><strong>' + esc(r.certificate_work_item || '--') + '</strong></div><div><span>证件有效期</span><strong>' + esc(r.certificate_expiry || '--') + '</strong></div><div><span>焊工代号</span><strong>' + esc(r.welder_code || '--') + '</strong></div>' + examDetailsHtml + '<div class="wide"><span>地址</span><strong>' + esc(r.address || '--') + '</strong></div></div>' +
      '<div class="card-footer"><span class="record-time">录入 ' + esc(displayTime(r.created_at)) + '</span><span class="mobile-actions"><button class="small-action" type="button" onclick="openRecordDetail(' + Number(r.id) + ')">详情</button><button class="small-action" type="button" onclick="openEmployeeArchive(' + Number(r.id) + ')">档案</button><button class="small-action" type="button" onclick="mobileAdminDownloadInformationCard(' + Number(r.id) + ',' + jsArg(r.name) + ')">信息卡</button>' + examAction + certificateAction + '<button class="small-action danger-action" type="button" onclick="deleteRecord(' + Number(r.id) + ')">删除</button></span></div></article>';
  }
  function recordPager() {
    var page = 1, total = 0, limit = 20;
    try { page = recordsPage; total = recordsTotal; limit = recordsLimit; } catch (e) { return ''; }
    var pages = Math.ceil(total / limit) || 1;
    if (pages <= 1) return '';
    return '<div class="pager"><button type="button" ' + (page <= 1 ? 'disabled' : '') + ' onclick="changeRecordsPage(' + (page - 1) + ')">上一页</button><span>第 ' + page + ' / ' + pages + ' 页 · 共 ' + total + ' 条</span><button type="button" ' + (page >= pages ? 'disabled' : '') + ' onclick="changeRecordsPage(' + (page + 1) + ')">下一页</button></div>';
  }
  function pendingPanel() {
    var query = String(state.pendingQuery || '').trim().toLowerCase();
    var selectedCompany = String(state.pendingCompany || '');
    var allUsers = getGlobalArray('users').filter(function (u) {
      return u && (u.status === 'approved' || u.status === 'disabled');
    });
    var companies = Array.from(new Set(allUsers.map(function (u) { return String(u.company || '').trim(); }).filter(Boolean))).sort();
    var companyOptions = [''].concat(companies).map(function (company) {
      return '<button type="button" onclick="mobileAdminSelectPendingCompany(' + jsArg(company) + ')">' + esc(company || '全部工作单位') + '</button>';
    }).join('');
    var users = allUsers.filter(function (u) {
      var companyMatch = !selectedCompany || String(u.company || '') === selectedCompany;
      return companyMatch && (!query || [u.username, u.real_name, u.company, u.phone].some(function (x) { return String(x || '').toLowerCase().indexOf(query) !== -1; }));
    });
    return '<section class="tab-panel ' + (state.tab === 'pending' ? 'is-active' : '') + '" data-panel="pending">' +
      '<div class="sheet"><h3 class="sheet-title">注册用户管理</h3><div class="list-line"><div>这里仅展示已通过或已停用的注册用户<small>待审核和已拒绝申请统一在右上角铃铛处理。</small></div><span class="state-pill">' + users.length + ' 人</span></div></div>' +
      '<div class="page-toolbar"><div class="company-combobox"><span class="search-glyph">' + icon('search') + '</span><input type="search" value="' + esc(state.pendingQuery) + '" placeholder="用户名、姓名、单位、手机号" oncompositionstart="mobileAdminCompositionStart(\'pending\')" oncompositionend="mobileAdminCompositionEnd(\'pending\',this.value)" oninput="mobileAdminPendingSearch(this.value,event)"><button class="company-toggle" type="button" aria-label="选择工作单位" onclick="mobileAdminTogglePendingCompany(event)">' + icon('down') + '</button><div class="company-options ' + (state.pendingCompanyOpen ? 'is-open' : '') + '">' + companyOptions + '</div></div></div>' +
      '<div class="section-heading"><h3>' + esc(selectedCompany || '全部工作单位') + '</h3><span>当前 ' + users.length + ' 人</span></div><div class="record-stack">' + (users.length ? users.map(userCard).join('') : '<div class="empty-state">没有符合条件的注册用户</div>') + '</div></section>';
  }
  function userCard(u) {
    var status = u.status === 'approved' ? '已通过' : (u.status === 'rejected' ? '已拒绝' : '待审批');
    if (u.status === 'disabled') status = '已停用';
    var registrationTime = u.created_at ? displayTime(u.created_at) : (u.first_record_at ? '历史账号 · 首次录入 ' + displayTime(u.first_record_at) : '历史账号（未留存时间）');
    var toggleLabel = u.status === 'disabled' ? '启用' : '停用';
    var toggleStatus = u.status === 'disabled' ? 'approved' : 'disabled';
    return '<article class="record-card"><div class="record-head"><div class="person-line"><div class="person"><div class="avatar">' + esc(initials(u.real_name || u.username)) + '</div><div><div class="person-name">' + esc(u.real_name || u.username) + '</div><div class="person-meta">账号：' + esc(u.username || '--') + '</div></div></div><span class="state-pill ' + (u.status === 'pending' ? 'warning' : '') + '">' + status + '</span></div></div>' +
      '<div class="record-details"><div class="wide"><span>工作单位</span><strong>' + esc(u.company || '--') + '</strong></div><div><span>联系电话</span><strong>' + esc(u.phone || u.username || '--') + '</strong></div><div><span>注册时间</span><strong>' + esc(registrationTime) + '</strong></div></div>' +
      '<div class="card-footer"><span class="record-time">审批请点右上角铃铛</span><span class="mobile-actions"><button class="small-action" type="button" onclick="openEditUserModal(' + Number(u.id) + ',' + jsArg(u.username) + ',' + jsArg(u.real_name) + ',' + jsArg(u.company) + ')">编辑</button><button class="small-action warning-action" type="button" onclick="mobileAdminSetUserStatus(' + Number(u.id) + ',' + jsArg(toggleStatus) + ')">' + toggleLabel + '</button><button class="small-action danger-action" type="button" onclick="handleDeleteUser(' + Number(u.id) + ')">删除</button></span></div></article>';
  }
  function settingsPanel() {
    if (state.settingsView !== 'home') return settingsDetailPanel();
    var config = state.settings.config;
    var start = config ? config.start_time : '--';
    var end = config ? config.end_time : '--';
    var regions = config && config.regions.length ? config.regions.join('、') : '未配置';
    var primaryRows = isPrimaryAdmin() ? settingsRow('二级管理员', '账号、权限与状态', 'admins') + settingsRow('清理资料', '按日期清理录入档案与上传文件', 'cleanup') : '';
    return '<section class="tab-panel ' + (state.tab === 'settings' ? 'is-active' : '') + '" data-panel="settings">' +
      settingsRow('系统配置', '考试 ' + start + ' – ' + end + ' · 区域 ' + regions, 'core') + settingsRow('培训单位', '查看当前单位与归属来源', 'units') + settingsRow('考试题库', '科目、题目、导入与更新', 'bank') + settingsRow('修改密码', '更新当前管理员密码', 'password') + primaryRows + settingsLogoutRow() + settingsNotice() + '</section>';
  }
  function settingsRow(title, detail, view) {
    return '<button class="settings-row" type="button" onclick="mobileAdminOpenSettings(\'' + view + '\')"><span class="settings-icon">' + icon('settings') + '</span><span class="settings-copy"><strong>' + title + '</strong><span>' + detail + '</span></span>' + icon('arrow') + '</button>';
  }
  function settingsLogoutRow() {
    return '<button class="settings-row settings-logout-row" type="button" onclick="mobileAdminLogout()"><span class="settings-icon">' + icon('logout') + '</span><span class="settings-copy"><strong>退出登录</strong><span>清除本机登录状态并返回登录页</span></span></button>';
  }
  function settingsNotice() {
    if (!state.settings.notice && !state.settings.error) return '';
    return '<div class="settings-notice ' + (state.settings.error ? 'is-error' : '') + '">' + esc(state.settings.error || state.settings.notice) + '</div>';
  }
  function settingsDetailHeader(title, detail) {
    return '<div class="settings-detail-header"><button type="button" class="settings-back" onclick="mobileAdminOpenSettings(\'home\')">‹</button><div><h3>' + esc(title) + '</h3><p>' + esc(detail) + '</p></div></div>';
  }
  function settingsDetailPanel() {
    var body = '';
    if (state.settingsView === 'core') body = settingsCorePanel();
    if (state.settingsView === 'units') body = settingsUnitsPanel();
    if (state.settingsView === 'bank') body = settingsBankPanel();
    if (state.settingsView === 'admins') body = settingsAdminsPanel();
    if (state.settingsView === 'password') body = settingsPasswordPanel();
    if (state.settingsView === 'cleanup') body = settingsCleanupPanel();
    return '<section class="tab-panel is-active settings-detail" data-panel="settings">' + body + settingsNotice() + '</section>';
  }
  function settingsCorePanel() {
    var config = state.settings.config;
    if (!config) return settingsDetailHeader('系统配置', '考试时间、区域和岗位') + '<div class="empty-state">正在读取系统配置…</div>';
    return settingsDetailHeader('系统配置', '考试时间、开放区域与岗位') + '<div class="sheet settings-form">' +
      '<div class="settings-field"><span>每日考试时间</span><div class="settings-time-row"><label class="settings-time-control"><span>开始</span><input id="mobile-config-start" type="time" value="' + esc(config.start_time) + '"></label><span class="settings-time-divider" aria-hidden="true">至</span><label class="settings-time-control"><span>截止</span><input id="mobile-config-end" type="time" value="' + esc(config.end_time) + '"></label></div></div>' +
      settingsTagEditor('开放区域', 'regions', config.regions, '如：尿素塔') + settingsTagEditor('岗位 / 工种', 'jobs', config.jobs, '如：电工') +
      '<button class="settings-primary" type="button" ' + (state.settings.busy ? 'disabled' : '') + ' onclick="mobileAdminSaveSettingsCore()">' + (state.settings.busy ? '保存中…' : '保存系统配置') + '</button></div>';
  }
  function settingsTagEditor(label, type, values, placeholder) {
    var tags = values.length ? values.map(function (value, index) { return '<span class="settings-tag">' + esc(value) + '<button type="button" aria-label="删除' + esc(value) + '" onclick="mobileAdminRemoveSettingsTag(\'' + type + '\',' + index + ')">×</button></span>'; }).join('') : '<span class="settings-empty">暂未添加</span>';
    return '<div class="settings-field"><span>' + label + '</span><div class="settings-tags">' + tags + '</div><div class="settings-inline-add"><input id="mobile-config-' + type + '" type="text" placeholder="' + esc(placeholder) + '"><button type="button" onclick="mobileAdminAddSettingsTag(\'' + type + '\')">添加</button></div></div>';
  }
  function settingsUnitsPanel() {
    var companies = [];
    try { companies = typeof recordsAllCompanies !== 'undefined' && Array.isArray(recordsAllCompanies) ? recordsAllCompanies : []; } catch (e) { /* ignore */ }
    return settingsDetailHeader('培训单位', '当前系统中已出现的工作单位') + '<div class="sheet"><p class="settings-hint">培训单位由注册账号的工作单位自动汇集。要调整归属，请编辑对应注册用户，不会影响已经录入的历史培训单位。</p>' +
      (companies.length ? companies.map(function (company) { return '<div class="list-line"><div>' + esc(company) + '<small>已在培训记录中使用</small></div><span class="value-tag">单位</span></div>'; }).join('') : '<div class="empty-state">暂未发现培训单位</div>') +
      '<button type="button" class="settings-primary" onclick="mobileAdminGo(\'pending\')">前往注册用户管理</button></div>';
  }
  function settingsBankPanel() {
    var subjects = state.settings.subjects;
    if (!subjects) return settingsDetailHeader('考试题库', '科目、题目与导入更新') + '<div class="empty-state">正在读取考试科目…</div>';
    return settingsDetailHeader('考试题库', '科目、题目与导入更新') + '<div class="sheet"><a href="/api/exam_bank/template" class="small-action" style="text-decoration:none; display:inline-flex; align-items:center; margin-bottom:10px;">下载题库模板 (.xlsx)</a><div class="settings-inline-add"><input id="mobile-bank-subject" type="text" placeholder="输入新科目名称"><button type="button" onclick="mobileAdminAddExamSubject()">新增科目</button></div><div class="settings-list">' +
      (subjects.length ? subjects.map(function (subject) { return '<div class="settings-list-card"><div><strong>' + esc(subject.name) + '</strong><small>Excel 题库可直接上传更新</small></div><div class="settings-list-actions"><label class="small-action">上传<input type="file" accept=".xlsx" onchange="mobileAdminUploadExamSubject(' + jsArg(subject.name) + ',this)"></label><button class="small-action danger-action" type="button" onclick="mobileAdminDeleteExamSubject(' + jsArg(subject.name) + ')">删除</button></div></div>'; }).join('') : '<div class="empty-state">暂未配置考试科目</div>') + '</div></div>';
  }
  function settingsAdminsPanel() {
    var admins = state.settings.admins;
    if (!admins) return settingsDetailHeader('二级管理员', '账号、权限与状态') + '<div class="empty-state">正在读取二级管理员…</div>';
    var editor = state.settings.adminEditor;
    var editorHtml = editor ? '<div class="sheet settings-form"><h4>' + (editor.id ? '编辑二级管理员' : '新增二级管理员') + '</h4><label>账号<input id="mobile-subadmin-username" value="' + esc(editor.username || '') + '" placeholder="手机号或用户名"></label><label>真实姓名<input id="mobile-subadmin-realname" value="' + esc(editor.real_name || '') + '" placeholder="真实姓名"></label><label>公司 / 部门<input id="mobile-subadmin-company" value="' + esc(editor.company || '') + '" placeholder="公司或部门"></label><label>' + (editor.id ? '新密码（留空不修改）' : '密码') + '<input id="mobile-subadmin-password" type="password" placeholder="至少 6 位"></label><div class="settings-form-actions"><button type="button" onclick="mobileAdminCancelSubAdminEdit()">取消</button><button class="settings-primary" type="button" onclick="mobileAdminSaveSubAdmin()">保存</button></div></div>' : '<button type="button" class="settings-primary" onclick="mobileAdminNewSubAdmin()">新增二级管理员</button>';
    return settingsDetailHeader('二级管理员', '账号、权限与状态') + editorHtml + '<div class="settings-list">' +
      (admins.length ? admins.map(function (admin) { return '<article class="settings-list-card"><div><strong>' + esc(admin.real_name || admin.username) + '</strong><small>' + esc(admin.username) + ' · ' + esc(admin.company || '--') + '</small></div><div class="settings-list-actions"><button class="small-action" type="button" onclick="mobileAdminEditSubAdmin(' + Number(admin.id) + ')">编辑</button><button class="small-action danger-action" type="button" onclick="mobileAdminDeleteSubAdmin(' + Number(admin.id) + ',' + jsArg(admin.username) + ')">删除</button></div></article>'; }).join('') : '<div class="empty-state">暂无二级管理员</div>') + '</div>';
  }
  function formatCleanupBytes(value) {
    var bytes = Number(value || 0);
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(2) + ' MB';
  }
  function settingsCleanupPanel() {
    var preview = state.settings.cleanupPreview;
    var result = state.settings.cleanupResult;
    var feedback = '';
    if (preview) {
      feedback = '<div class="settings-notice"><strong>清理预览</strong><br>' + esc(preview.start_date) + ' 至 ' + esc(preview.end_date) + '：将删除 ' + Number(preview.record_count || 0) + ' 条录入档案、' + Number(preview.update_request_count || 0) + ' 条关联修改申请、' + Number(preview.file_count || 0) + ' 个文件，预计释放 ' + formatCleanupBytes(preview.estimated_bytes) + '。<br><small>考试记录、注册账号、系统配置和题库不会删除。</small></div>';
    }
    if (result) {
      feedback = '<div class="settings-notice"><strong>清理完成</strong><br>已删除 ' + Number(result.record_count || 0) + ' 条录入档案、' + Number(result.file_count || 0) + ' 个文件，实际释放 ' + formatCleanupBytes(result.bytes_reclaimed) + '。考试记录仍已保留。</div>';
    }
    return settingsDetailHeader('清理资料', '按录入日期清理服务器中的培训档案') + '<div class="sheet settings-form">' +
      '<p class="settings-hint">此操作永久删除人员档案、现场照片、身份证裁切图、登记卡及该档案关联的待审核修改申请。注册用户、题库和考试记录会保留。</p>' +
      '<label>开始日期<input type="date" value="' + esc(state.settings.cleanupStart) + '" onchange="mobileAdminSetCleanupDate(\'start\',this.value)"></label>' +
      '<label>结束日期<input type="date" value="' + esc(state.settings.cleanupEnd) + '" onchange="mobileAdminSetCleanupDate(\'end\',this.value)"></label>' +
      '<div class="settings-form-actions"><button type="button" onclick="mobileAdminPreviewCleanup()">预览范围</button><button class="settings-primary" type="button" style="background:#dc2626;border-color:#ef4444;" ' + (state.settings.busy ? 'disabled' : '') + ' onclick="mobileAdminRunCleanup()">永久清理</button></div>' + feedback + '</div>';
  }
  function settingsPasswordPanel() {
    return settingsDetailHeader('管理员账户', '维护签发姓名及密码') + '<div class="sheet settings-form"><label>姓名（用于合格证批准人）<input id="mobile-profile-name" type="text" maxlength="50" value="' + esc(state.settings.profileName) + '" placeholder="请输入姓名"></label><button class="settings-primary" type="button" onclick="mobileAdminSaveProfileName()">保存姓名</button><label>当前密码<input id="mobile-password-old" type="password" autocomplete="current-password"></label><label>新密码<input id="mobile-password-new" type="password" autocomplete="new-password" placeholder="至少 6 位"></label><label>确认新密码<input id="mobile-password-confirm" type="password" autocomplete="new-password"></label><button class="settings-primary" type="button" onclick="mobileAdminChangePassword()">保存新密码</button></div>';
  }
  function examPanel() {
    var company = '', subject = '', query = '';
    try { company = document.getElementById('exam-filter-company').value || ''; } catch (e) { /* ignore */ }
    try { subject = document.getElementById('exam-filter-type').value || ''; } catch (e) { /* ignore */ }
    try { query = typeof examFilterName !== 'undefined' ? examFilterName : ''; } catch (e) { query = ''; }
    var companies = [];
    try { companies = typeof allCompanies !== 'undefined' && Array.isArray(allCompanies) ? allCompanies : []; } catch (e) { companies = []; }
    var subjects = [];
    var subjectSelect = document.getElementById('exam-filter-type');
    if (subjectSelect) subjects = Array.prototype.map.call(subjectSelect.options, function (option) { return option.value; }).filter(Boolean);
    var recordCount = mobileExamRecords.length;
    var passCount = mobileExamRecords.filter(function (item) { return Number(item.score) >= 90; }).length;
    var companyOptions = [''].concat(companies).map(function (item) { return '<button type="button" onclick="mobileAdminSelectExamCompany(' + jsArg(item) + ')">' + esc(item || '全部工作单位') + '</button>'; }).join('');
    var subjectOptions = [''].concat(subjects).map(function (item) { return '<button type="button" class="filter-option ' + (subject === item ? 'is-selected' : '') + '" onclick="mobileAdminSelectExamSubject(' + jsArg(item) + ')">' + esc(item || '全部科目') + '</button>'; }).join('');
    return '<section class="tab-panel ' + (state.tab === 'exam' ? 'is-active' : '') + '" data-panel="exam">' +
      '<div class="sheet exam-summary"><div class="score-ring">' + (recordCount ? Math.round(passCount * 100 / recordCount) : 0) + '%</div><div><h3 class="sheet-title">理论考试</h3><div class="summary-note">共 ' + recordCount + ' 人，合格 ' + passCount + ' 人；交卷前须本人签字。<a href="/exam" target="_blank" rel="noopener" style="color:#818cf8;margin-left:6px;text-decoration:none;font-weight:600;">打开考试页 →</a><button type="button" onclick="openExamQrModal()" style="margin-left:8px;padding:2px 8px;border:1px solid rgba(129,140,248,0.45);border-radius:6px;background:rgba(99,102,241,0.18);color:#c7d2fe;font-size:0.74rem;font-weight:600;cursor:pointer;">查看二维码</button></div></div></div>' +
      '<div class="page-toolbar"><div class="company-combobox"><span class="search-glyph">' + icon('search') + '</span><input type="search" value="' + esc(query) + '" placeholder="姓名、单位、身份证、手机号" oncompositionstart="mobileAdminCompositionStart(\'exam\')" oncompositionend="mobileAdminCompositionEnd(\'exam\',this.value)" oninput="mobileAdminExamSearch(this.value,event)"><button class="company-toggle" type="button" onclick="mobileAdminToggleExamCompany(event)">' + icon('down') + '</button><div class="company-options ' + (state.examCompanyOpen ? 'is-open' : '') + '">' + companyOptions + '</div></div><button class="toolbar-btn" type="button" aria-label="筛选理论考试" onclick="mobileAdminToggleExamFilters(event)">' + icon('filter') + '</button></div>' +
      '<div class="filter-panel ' + (state.examFiltersOpen ? 'is-open' : '') + '"><div class="filter-group"><span class="filter-group-label">考试科目</span><div class="filter-options">' + subjectOptions + '</div></div><div class="filter-panel-actions"><button type="button" onclick="mobileAdminClearExamFilters()">重置</button><button type="button" class="apply-filter" onclick="mobileAdminToggleExamFilters()">完成</button></div></div>' +
      '<div class="section-heading"><h3>' + esc(company || '全部工作单位') + '</h3><span>成绩为最后一次</span></div><div class="record-stack">' +
      (mobileExamRecords.length ? mobileExamRecords.map(examCard).join('') : '<div class="empty-state">没有符合条件的理论考试记录</div>') + '</div>' + examPager() + '</section>';
  }
  function examCard(record) {
    var pass = Number(record.score) >= 90;
    var signed = Number(record.is_signed) === 1;
    var history = Array.isArray(record.history) ? record.history : [];
    var multiple = history.length > 1;
    var expanded = multiple && state.examHistoryId === record.id;
    var today = isToday(record.created_at);
    var historyHtml = multiple ? '<div class="exam-history"><div class="exam-history-title">历史考试记录（' + history.length + ' 次）</div>' + history.map(function (item, index) {
      var itemPass = Number(item.score) >= 90;
      var itemSigned = Number(item.is_signed) === 1;
      var itemSignNote = itemPass ? (itemSigned ? ' · <span style="color:#34d399;">已签字</span>' : ' · <span style="color:#fbbf24;">待签字</span>') : '';
      return '<div class="exam-attempt"><div><strong>第 ' + (index + 1) + ' 次 · <span class="' + (itemPass ? 'exam-pass' : 'exam-fail') + '">' + esc(item.score) + ' 分</span>' + itemSignNote + '</strong><span>' + esc(displayDateTime(item.created_at)) + ' · 用时 ' + esc(item.duration || '--') + '</span></div><button class="exam-detail-button" type="button" onclick="event.stopPropagation();viewExamDetail(' + Number(item.id) + ')">考试详情</button></div>';
    }).join('') + '</div>' : '';
    var toggle = multiple ? ' onclick="mobileAdminToggleExamHistory(' + Number(record.id) + ')"' : '';
    return '<article class="record-card exam-card ' + (today ? 'today' : 'past') + ' ' + (expanded ? 'is-expanded' : '') + '"><button class="exam-card-toggle" type="button"' + toggle + '><div class="person-line"><div><div class="person-name">' + esc(record.name) + (multiple ? ' <small>（考试 ' + history.length + ' 次）</small>' : '') + '</div><div class="person-meta">' + esc(record.company || '--') + ' · ' + esc(record.exam_type || '--') + '</div></div><span class="state-pill exam-result ' + (pass ? 'high' : 'low') + '">' + esc(record.score) + ' 分</span></div><div class="exam-card-meta"><span class="' + (today ? 'today-label' : '') + '">' + (today ? '今日考试' : '历史考试') + ' · ' + esc(displayTime(record.created_at)) + '</span><span>' + (multiple ? (expanded ? '收起历史' : '查看历史') : (pass ? '一次通过' : '未通过')) + '</span></div></button><div class="card-footer"><span class="record-time">' + (pass ? (signed ? '成绩合格 · 已签字' : '成绩合格 · 待签字') : '成绩未达标') + '</span><button class="exam-detail-button" type="button" onclick="viewExamDetail(' + Number(record.id) + ')">考试详情</button></div>' + historyHtml + '</article>';
  }
  function examPager() {
    var page = 1, total = 0, limit = 20;
    try { page = examRecordsPage; total = examRecordsTotal; limit = examRecordsLimit; } catch (e) { return ''; }
    var pages = Math.ceil(total / limit) || 1;
    if (pages <= 1) return '';
    return '<div class="pager"><button type="button" ' + (page <= 1 ? 'disabled' : '') + ' onclick="changeExamPage(' + (page - 1) + ')">上一页</button><span>第 ' + page + ' / ' + pages + ' 页 · 共 ' + total + ' 条</span><button type="button" ' + (page >= pages ? 'disabled' : '') + ' onclick="changeExamPage(' + (page + 1) + ')">下一页</button></div>';
  }
  function nav() {
    var tabs = [['records', '记录', 'records'], ['pending', '注册', 'users'], ['exam', '理论', 'exam'], ['settings', '设置', 'settings']];
    return '<nav class="app-nav" aria-label="移动管理导航">' + tabs.map(function (tab) { return '<button class="nav-item ' + (state.tab === tab[0] ? 'is-active' : '') + '" type="button" onclick="mobileAdminGo(\'' + tab[0] + '\')">' + icon(tab[2]) + '<span>' + tab[1] + '</span></button>'; }).join('') + '</nav>';
  }
  function render() {
    if (!isMobile()) return;
    root.innerHTML = '<div class="phone">' + rootHeader() + '<main class="content">' + recordPanel() + pendingPanel() + examPanel() + settingsPanel() + '</main>' + nav() + '</div>';
    moveBell(true);
  }
  function moveBell(toMobile) {
    if (!bell) return;
    var slot = root.querySelector('#mobile-live-bell-slot');
    if (toMobile && slot && bell.parentNode !== slot) slot.appendChild(bell);
    if (!toMobile && bellHome && bell.parentNode !== bellHome) bellHome.insertBefore(bell, bellNext);
  }
  function loadCurrentTab() {
    if (state.tab === 'records' && typeof window.loadRecords === 'function') window.loadRecords();
    if (state.tab === 'pending' && typeof window.loadPendingUsers === 'function') window.loadPendingUsers();
    if (state.tab === 'exam' && typeof window.loadExamRecords === 'function') {
      if (typeof window.loadExamSubjectOptions === 'function') window.loadExamSubjectOptions();
      window.loadExamRecords();
      if (typeof window.loadExamCompanyOptions === 'function') window.loadExamCompanyOptions();
    }
  }
  function activate() {
    document.body.classList.add('mobile-admin-live-enabled');
    render();
    loadCurrentTab();
  }
  function deactivate() {
    document.body.classList.remove('mobile-admin-live-enabled');
    moveBell(false);
  }
  function onBreakpointChange() { if (isMobile()) activate(); else deactivate(); }

  function wrap(name, after) {
    var original = window[name];
    if (typeof original !== 'function' || original.__mobileLiveWrapped) return;
    function wrapped() {
      var result = original.apply(this, arguments);
      after.apply(this, arguments);
      return result;
    }
    wrapped.__mobileLiveWrapped = true;
    window[name] = wrapped;
  }
  wrap('renderRecords', function () { if (isMobile() && state.tab === 'records') render(); });
  wrap('renderPendingUsers', function () { if (isMobile() && state.tab === 'pending') render(); });
  wrap('renderExamRecords', function (records) { mobileExamRecords = Array.isArray(records) ? records : []; if (isMobile() && state.tab === 'exam') render(); });
  wrap('switchAdminTab', function (tab) { if (!isMobile()) return; state.tab = tab === 'config' ? 'settings' : tab; render(); });

  window.mobileAdminGo = function (tab) {
    state.tab = tab;
    state.downloadOpen = false;
    if (tab === 'settings') { if (!state.settings.config) loadSettingsCore(); render(); return; }
    if (typeof window.switchAdminTab === 'function') window.switchAdminTab(tab);
    else { render(); loadCurrentTab(); }
  };
  window.mobileAdminToggleRecordCompany = function (event) { if (event) event.stopPropagation(); state.recordCompanyOpen = !state.recordCompanyOpen; state.downloadOpen = false; render(); };
  window.mobileAdminSelectRecordCompany = function (company) {
    state.recordCompanyOpen = false;
    try { filterCompany = company; recordsPage = 1; document.getElementById('filter-company').value = company; } catch (e) { /* page loading */ }
    if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
  };
  window.mobileAdminCompositionStart = function (field) {
    if (!state.composing.hasOwnProperty(field)) return;
    state.composing[field] = true;
    if (field === 'record') clearTimeout(searchTimer);
    if (field === 'exam') clearTimeout(examSearchTimer);
  };
  window.mobileAdminCompositionEnd = function (field, value) {
    if (!state.composing.hasOwnProperty(field)) return;
    state.composing[field] = false;
    if (field === 'record') window.mobileAdminRecordSearch(value);
    else if (field === 'exam') window.mobileAdminExamSearch(value);
    else if (field === 'pending') window.mobileAdminPendingSearch(value);
  };
  window.mobileAdminToggleExamCompany = function (event) { if (event) event.stopPropagation(); state.examCompanyOpen = !state.examCompanyOpen; render(); };
  window.mobileAdminSelectExamCompany = function (company) {
    state.examCompanyOpen = false;
    var input = document.getElementById('exam-filter-company');
    if (input) input.value = company;
    try { examRecordsPage = 1; } catch (e) { /* ignore */ }
    if (typeof window.loadExamRecords === 'function') window.loadExamRecords(); else render();
  };
  window.mobileAdminExamSearch = function (value, event) {
    if (state.composing.exam || (event && event.isComposing)) return;
    clearTimeout(examSearchTimer);
    examSearchTimer = setTimeout(function () {
      try { examFilterName = value; examRecordsPage = 1; document.getElementById('exam-filter-name').value = value; } catch (e) { /* ignore */ }
      if (typeof window.loadExamRecords === 'function') window.loadExamRecords();
    }, 260);
  };
  window.mobileAdminToggleExamFilters = function (event) { if (event) event.stopPropagation(); state.examFiltersOpen = !state.examFiltersOpen; render(); };
  window.mobileAdminSelectExamSubject = function (subject) {
    var select = document.getElementById('exam-filter-type');
    if (select) select.value = subject;
    try { examRecordsPage = 1; } catch (e) { /* ignore */ }
    if (typeof window.loadExamRecords === 'function') window.loadExamRecords(); else render();
  };
  window.mobileAdminClearExamFilters = function () {
    state.examFiltersOpen = false;
    var company = document.getElementById('exam-filter-company');
    var subject = document.getElementById('exam-filter-type');
    var search = document.getElementById('exam-filter-name');
    if (company) company.value = '';
    if (subject) subject.value = '';
    if (search) search.value = '';
    try { examFilterName = ''; examRecordsPage = 1; } catch (e) { /* ignore */ }
    if (typeof window.loadExamRecords === 'function') window.loadExamRecords(); else render();
  };
  window.mobileAdminToggleExamHistory = function (id) { state.examHistoryId = state.examHistoryId === id ? null : id; render(); };
  window.mobileAdminRecordSearch = function (value, event) {
    if (state.composing.record || (event && event.isComposing)) return;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(function () {
      try { filterName = value; recordsPage = 1; document.getElementById('filter-name').value = value; } catch (e) { /* page loading */ }
      if (typeof window.loadRecords === 'function') window.loadRecords();
    }, 260);
  };
  window.mobileAdminToggleRecordFilters = function (event) { if (event) event.stopPropagation(); state.recordFiltersOpen = !state.recordFiltersOpen; state.downloadOpen = false; render(); };
  window.mobileAdminSetRecordStatus = function (status) { state.recordStatus = status; render(); };
  window.mobileAdminSetRecordOutcome = function (outcome) {
    state.recordOutcome = state.recordOutcome === outcome ? '' : outcome;
    try { filterRecordStatus = state.recordOutcome; recordsPage = 1; } catch (e) { /* page loading */ }
    if (typeof window.updateRecordStatusFilterButtons === 'function') window.updateRecordStatusFilterButtons();
    if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
  };
  window.mobileAdminToggleRecordRegion = function (region) {
    var idx = state.recordRegions.indexOf(region);
    if (idx !== -1) state.recordRegions.splice(idx, 1); else state.recordRegions.push(region);
    try { filterRegions = state.recordRegions.slice(); recordsPage = 1; } catch (e) { /* PC 端未初始化 */ }
    if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
  };
  window.mobileAdminClearRecordRegionFilter = function () {
    state.recordRegions = [];
    try { filterRegions = []; recordsPage = 1; } catch (e) { /* PC 端未初始化 */ }
    if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
  };
  window.mobileAdminSelectRecordJob = function (job) {
    state.recordJob = job || '';
    try {
      filterJob = state.recordJob;
      recordsPage = 1;
      var sel = document.getElementById('filter-job');
      if (sel) sel.value = state.recordJob;
    } catch (e) {}
    if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
  };
  window.mobileAdminSelectRecordTeam = function (team) {
    state.recordTeam = team || '';
    try {
      filterTeam = state.recordTeam;
      recordsPage = 1;
      var sel = document.getElementById('filter-team');
      if (sel) sel.value = state.recordTeam;
    } catch (e) {}
    if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
  };
  window.mobileAdminSyncJob = function (job) {
    state.recordJob = job || '';
    render();
  };
  window.mobileAdminSyncTeam = function (team) {
    state.recordTeam = team || '';
    render();
  };
  window.mobileAdminClearJobTeam = function () {
    state.recordJob = '';
    state.recordTeam = '';
    render();
  };
  window.mobileAdminClearRecordFilters = function () {
    state.recordStatus = 'all'; state.recordOutcome = ''; state.recordRegions = []; state.recordJob = ''; state.recordTeam = ''; state.recordFiltersOpen = false;
    try {
      filterName = ''; filterCompany = ''; filterRecordStatus = ''; filterRegions = []; filterJob = ''; filterTeam = ''; recordsPage = 1;
      document.getElementById('filter-name').value = '';
      document.getElementById('filter-company').value = '';
      var regionSel = document.getElementById('filter-regions'); if (regionSel) regionSel.value = '';
      var jobSel = document.getElementById('filter-job'); if (jobSel) jobSel.value = '';
      var teamSel = document.getElementById('filter-team'); if (teamSel) teamSel.value = '';
    } catch (e) { /* ignore */ }
    if (typeof window.updateRecordStatusFilterButtons === 'function') window.updateRecordStatusFilterButtons();
    if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
  };
  window.mobileAdminToggleDownload = function (event) { if (event) event.stopPropagation(); state.downloadOpen = !state.downloadOpen; state.recordCompanyOpen = false; render(); };
  window.mobileAdminExport = function (format) { state.downloadOpen = false; render(); if (typeof window.exportData === 'function') window.exportData(format); };
  window.mobileAdminTogglePageRecords = function () {
    var rows = recordsForMobile();
    var shouldSelect = rows.length > 0 && !rows.every(function (record) { return selectedRecord(record.id); });
    try {
      rows.forEach(function (record) {
        if (shouldSelect) {
          selectedRecordsMap.set(record.id, record);
          deselectedRecordIds.delete(record.id);
        } else {
          selectedRecordsMap.delete(record.id);
          deselectedRecordIds.add(record.id);
        }
      });
      if (typeof window.renderRecords === 'function') window.renderRecords();
    } catch (e) { render(); }
    render();
  };
  window.mobileAdminToggleRecord = function (id, checked) { if (typeof window.handleSingleCheckboxChange === 'function') window.handleSingleCheckboxChange({ checked: checked }, id); else render(); };
  window.mobileAdminDownloadInformationCard = function (id, name) {
    if (typeof window.downloadFileWithToken === 'function') window.downloadFileWithToken('/api/record/download_info_card/' + id, (name || '人员') + '信息卡.pdf', false);
  };
  window.mobileAdminDownloadCertificate = function (id, name) {
    if (typeof window.downloadFileWithToken === 'function') window.downloadFileWithToken('/api/admin/record/' + id + '/download_certificate', (name || '人员') + '合格证.jpg', false);
  };
  window.mobileAdminIssueCertificate = async function (id) {
    try {
      var result = await requestSettings('/api/admin/record/' + id + '/issue_certificate', { method: 'POST', headers: authHeaders() });
      setSettingsMessage(result.message || '合格证已签发', false);
      if (typeof window.loadRecords === 'function') window.loadRecords(); else render();
    } catch (error) {
      if (typeof window.showAlert === 'function') window.showAlert('error', error.message || '签发失败');
    }
  };
  window.mobileAdminPendingSearch = function (value, event) { if (state.composing.pending || (event && event.isComposing)) return; state.pendingQuery = value; render(); };
  window.mobileAdminTogglePendingCompany = function (event) { if (event) event.stopPropagation(); state.pendingCompanyOpen = !state.pendingCompanyOpen; state.recordCompanyOpen = false; render(); };
  window.mobileAdminSelectPendingCompany = function (company) { state.pendingCompany = company || ''; state.pendingCompanyOpen = false; render(); };
  function authHeaders() {
    try { return { 'Authorization': token }; } catch (e) { return {}; }
  }
  function setSettingsMessage(message, isError) {
    state.settings.notice = isError ? '' : message;
    state.settings.error = isError ? message : '';
  }
  async function requestSettings(url, options) {
    var response = await fetch(url, options || { headers: authHeaders() });
    var result = await response.json().catch(function () { return {}; });
    if (!response.ok || result.code !== 200) throw new Error(result.detail || result.message || '操作失败');
    return result;
  }
  async function loadSettingsCore() {
    try {
      state.settings.error = '';
      var result = await requestSettings('/api/admin/config', { headers: authHeaders() });
      var data = result.data || {};
      state.settings.config = {
        start_time: data.exam_start_time || '08:00',
        end_time: data.exam_end_time || '12:00',
        regions: String(data.regions || '').split(',').map(function (item) { return item.trim(); }).filter(Boolean),
        jobs: String(data.job_types || '').split(',').map(function (item) { return item.trim(); }).filter(Boolean)
      };
      if (typeof window.loadSystemConfig === 'function') window.loadSystemConfig();
    } catch (error) { setSettingsMessage(error.message || '读取系统配置失败', true); }
    if (isMobile() && state.tab === 'settings') render();
  }
  async function loadSettingsSubjects() {
    try {
      state.settings.error = '';
      var result = await requestSettings('/api/exam_subjects', { headers: authHeaders() });
      state.settings.subjects = result.data || [];
    } catch (error) { setSettingsMessage(error.message || '读取考试科目失败', true); state.settings.subjects = []; }
    if (isMobile() && state.tab === 'settings') render();
  }
  async function loadSettingsAdmins() {
    try {
      state.settings.error = '';
      var result = await requestSettings('/api/admin/sub_admins', { headers: authHeaders() });
      state.settings.admins = result.data || [];
    } catch (error) { setSettingsMessage(error.message || '读取二级管理员失败', true); state.settings.admins = []; }
    if (isMobile() && state.tab === 'settings') render();
  }
  async function loadProfileName() {
    if (state.settings.profileLoaded) return;
    try {
      var result = await requestSettings('/api/user/status', { headers: authHeaders() });
      state.settings.profileName = (result.data && result.data.real_name) || '';
      state.settings.profileLoaded = true;
    } catch (error) { setSettingsMessage(error.message || '读取管理员姓名失败', true); }
    if (isMobile() && state.tab === 'settings' && state.settingsView === 'password') render();
  }
  window.mobileAdminOpenSettings = function (view) {
    if (!isPrimaryAdmin() && (view === 'admins' || view === 'cleanup')) {
      state.settingsView = 'home';
      render();
      return;
    }
    state.settingsView = view;
    state.settings.notice = '';
    state.settings.error = '';
    if (view === 'home' && !state.settings.config) loadSettingsCore();
    if (view === 'core') { state.settings.config = null; loadSettingsCore(); }
    if (view === 'units' && typeof window.loadCompanies === 'function') Promise.resolve(window.loadCompanies()).then(function () { if (isMobile() && state.tab === 'settings') render(); });
    if (view === 'bank') { state.settings.subjects = null; loadSettingsSubjects(); }
    if (view === 'admins') { state.settings.admins = null; state.settings.adminEditor = null; loadSettingsAdmins(); }
    if (view === 'password') loadProfileName();
    if (view === 'cleanup') { state.settings.cleanupPreview = null; state.settings.cleanupResult = null; }
    render();
  };
  window.mobileAdminRefreshPermissions = function () {
    if (!isPrimaryAdmin() && (state.settingsView === 'admins' || state.settingsView === 'cleanup')) state.settingsView = 'home';
    if (isMobile()) render();
  };
  window.mobileAdminSetCleanupDate = function (kind, value) {
    if (kind === 'start') state.settings.cleanupStart = value || '';
    if (kind === 'end') state.settings.cleanupEnd = value || '';
    state.settings.cleanupPreview = null;
    state.settings.cleanupResult = null;
  };
  function getCleanupDates() {
    var start = state.settings.cleanupStart;
    var end = state.settings.cleanupEnd;
    if (!start || !end) throw new Error('请选择完整的清理日期范围');
    if (start > end) throw new Error('开始日期不能晚于结束日期');
    return { start: start, end: end };
  }
  window.mobileAdminPreviewCleanup = async function () {
    try {
      var dates = getCleanupDates();
      state.settings.busy = true;
      render();
      var result = await requestSettings('/api/admin/storage-cleanup/preview?start_date=' + encodeURIComponent(dates.start) + '&end_date=' + encodeURIComponent(dates.end), { headers: authHeaders() });
      state.settings.cleanupPreview = result.data || null;
      state.settings.cleanupResult = null;
      setSettingsMessage('', false);
    } catch (error) {
      setSettingsMessage(error.message || '无法预览清理范围', true);
    }
    state.settings.busy = false;
    render();
  };
  window.mobileAdminRunCleanup = async function () {
    try {
      var dates = getCleanupDates();
      var phrase = window.prompt('此操作不可恢复。请输入“清理资料”确认永久删除：');
      if (phrase === null) return;
      if (phrase !== '清理资料') throw new Error('确认文字不正确，未执行清理');
      state.settings.busy = true;
      render();
      var formData = new FormData();
      formData.append('start_date', dates.start);
      formData.append('end_date', dates.end);
      formData.append('confirm_phrase', phrase);
      var result = await requestSettings('/api/admin/storage-cleanup', { method: 'POST', headers: authHeaders(), body: formData });
      state.settings.cleanupResult = result.data || null;
      state.settings.cleanupPreview = null;
      setSettingsMessage(result.message || '资料清理完成', false);
      if (typeof window.loadRecords === 'function') window.loadRecords();
    } catch (error) {
      setSettingsMessage(error.message || '资料清理失败', true);
    }
    state.settings.busy = false;
    render();
  };
  window.mobileAdminLogout = function () {
    if (!confirm('确定退出当前管理员账号吗？')) return;
    if (typeof window.logout === 'function') {
      window.logout();
      return;
    }
    localStorage.clear();
    sessionStorage.clear();
    window.location.href = '/login';
  };
  window.mobileAdminAddSettingsTag = function (type) {
    var config = state.settings.config;
    var input = document.getElementById('mobile-config-' + type);
    var value = input ? input.value.trim() : '';
    if (!config || !value) return;
    var target = type === 'regions' ? config.regions : config.jobs;
    if (target.indexOf(value) !== -1) { setSettingsMessage('该项已经存在', true); render(); return; }
    target.push(value);
    render();
  };
  window.mobileAdminRemoveSettingsTag = function (type, index) {
    var config = state.settings.config;
    if (!config) return;
    var target = type === 'regions' ? config.regions : config.jobs;
    target.splice(index, 1);
    render();
  };
  window.mobileAdminSaveSettingsCore = async function () {
    var config = state.settings.config;
    var start = document.getElementById('mobile-config-start');
    var end = document.getElementById('mobile-config-end');
    if (!config || !start || !end || !start.value || !end.value) { setSettingsMessage('请完整填写考试时间', true); render(); return; }
    config.start_time = start.value;
    config.end_time = end.value;
    state.settings.busy = true;
    render();
    try {
      var formData = new FormData();
      formData.append('start_time', config.start_time);
      formData.append('end_time', config.end_time);
      formData.append('regions', config.regions.join(','));
      formData.append('job_types', config.jobs.join(','));
      await requestSettings('/api/admin/config', { method: 'POST', headers: authHeaders(), body: formData });
      setSettingsMessage('系统配置已保存', false);
      if (typeof window.loadSystemConfig === 'function') window.loadSystemConfig();
    } catch (error) { setSettingsMessage(error.message || '保存系统配置失败', true); }
    state.settings.busy = false;
    render();
  };
  window.mobileAdminAddExamSubject = async function () {
    var input = document.getElementById('mobile-bank-subject');
    var name = input ? input.value.trim() : '';
    if (!name) { setSettingsMessage('请输入科目名称', true); render(); return; }
    try {
      var formData = new FormData(); formData.append('name', name);
      await requestSettings('/api/admin/add_exam_subject', { method: 'POST', headers: authHeaders(), body: formData });
      setSettingsMessage('已新增科目：' + name, false);
      await loadSettingsSubjects();
    } catch (error) { setSettingsMessage(error.message || '新增科目失败', true); render(); }
  };
  window.mobileAdminDeleteExamSubject = async function (name) {
    if (!confirm('确定删除科目“' + name + '”吗？题库文件会保留，但该科目不能再用于考试。')) return;
    try {
      var formData = new FormData(); formData.append('name', name);
      await requestSettings('/api/admin/delete_exam_subject', { method: 'POST', headers: authHeaders(), body: formData });
      setSettingsMessage('已删除科目：' + name, false);
      await loadSettingsSubjects();
    } catch (error) { setSettingsMessage(error.message || '删除科目失败', true); render(); }
  };
  window.mobileAdminUploadExamSubject = async function (name, input) {
    var file = input && input.files ? input.files[0] : null;
    if (!file) return;
    try {
      var formData = new FormData(); formData.append('exam_type', name); formData.append('file', file);
      var result = await requestSettings('/api/admin/upload_exam_bank', { method: 'POST', headers: authHeaders(), body: formData });
      setSettingsMessage(name + '题库已更新，共 ' + (result.question_count || 0) + ' 道题', false);
    } catch (error) { setSettingsMessage(error.message || '上传题库失败', true); }
    if (input) input.value = '';
    render();
  };
  window.mobileAdminNewSubAdmin = function () { state.settings.adminEditor = {}; render(); };
  window.mobileAdminCancelSubAdminEdit = function () { state.settings.adminEditor = null; render(); };
  window.mobileAdminEditSubAdmin = function (id) {
    var source = (state.settings.admins || []).filter(function (item) { return Number(item.id) === Number(id); })[0];
    if (!source) return;
    state.settings.adminEditor = { id: source.id, username: source.username, real_name: source.real_name, company: source.company };
    render();
  };
  window.mobileAdminSaveSubAdmin = async function () {
    var editor = state.settings.adminEditor || {};
    var username = (document.getElementById('mobile-subadmin-username') || {}).value || '';
    var realName = (document.getElementById('mobile-subadmin-realname') || {}).value || '';
    var company = (document.getElementById('mobile-subadmin-company') || {}).value || '';
    var password = (document.getElementById('mobile-subadmin-password') || {}).value || '';
    username = username.trim(); realName = realName.trim(); company = company.trim(); password = password.trim();
    if (!username || !realName || !company || (!editor.id && !password)) { setSettingsMessage('请填写所有必填项；新增管理员必须设置密码', true); render(); return; }
    if (password && password.length < 6) { setSettingsMessage('密码长度不能少于 6 位', true); render(); return; }
    try {
      var formData = new FormData();
      formData.append('username', username); formData.append('real_name', realName); formData.append('company', company);
      var url = '/api/admin/add_sub_admin';
      if (editor.id) { url = '/api/admin/update_sub_admin'; formData.append('sub_admin_id', editor.id); formData.append('new_username', username); formData.append('new_password', password); }
      else formData.append('password', password);
      await requestSettings(url, { method: 'POST', headers: authHeaders(), body: formData });
      state.settings.adminEditor = null;
      setSettingsMessage(editor.id ? '二级管理员已更新' : '二级管理员已添加', false);
      await loadSettingsAdmins();
    } catch (error) { setSettingsMessage(error.message || '保存二级管理员失败', true); render(); }
  };
  window.mobileAdminDeleteSubAdmin = async function (id, name) {
    if (!confirm('确定删除二级管理员“' + name + '”吗？')) return;
    try {
      var formData = new FormData(); formData.append('sub_admin_id', id);
      await requestSettings('/api/admin/delete_sub_admin', { method: 'POST', headers: authHeaders(), body: formData });
      setSettingsMessage('二级管理员已删除', false);
      await loadSettingsAdmins();
    } catch (error) { setSettingsMessage(error.message || '删除二级管理员失败', true); render(); }
  };
  window.mobileAdminChangePassword = async function () {
    var oldPassword = (document.getElementById('mobile-password-old') || {}).value || '';
    var newPassword = (document.getElementById('mobile-password-new') || {}).value || '';
    var confirmPassword = (document.getElementById('mobile-password-confirm') || {}).value || '';
    if (!oldPassword || !newPassword || !confirmPassword) { setSettingsMessage('请完整填写密码', true); render(); return; }
    if (newPassword.length < 6) { setSettingsMessage('新密码长度不能少于 6 位', true); render(); return; }
    if (newPassword !== confirmPassword) { setSettingsMessage('两次输入的新密码不一致', true); render(); return; }
    if (!confirm('确定修改管理员密码吗？修改后需要重新登录。')) return;
    try {
      var formData = new FormData(); formData.append('old_password', oldPassword); formData.append('new_password', newPassword);
      await requestSettings('/api/admin/update_password', { method: 'POST', headers: authHeaders(), body: formData });
      setSettingsMessage('密码修改成功，即将重新登录', false);
      render();
      setTimeout(function () { if (typeof window.logout === 'function') window.logout(); }, 1200);
    } catch (error) { setSettingsMessage(error.message || '修改密码失败', true); render(); }
  };
  window.mobileAdminSaveProfileName = async function () {
    var input = document.getElementById('mobile-profile-name');
    var name = input ? input.value.trim() : '';
    if (!name) { setSettingsMessage('请填写签发姓名', true); render(); return; }
    try {
      var formData = new FormData(); formData.append('real_name', name);
      var result = await requestSettings('/api/admin/profile/name', { method: 'POST', headers: authHeaders(), body: formData });
      state.settings.profileName = name;
      state.settings.profileLoaded = true;
      setSettingsMessage(result.message || '姓名已保存', false);
    } catch (error) { setSettingsMessage(error.message || '姓名保存失败', true); }
    render();
  };
  window.mobileAdminSetUserStatus = async function (id, status) {
    var action = status === 'disabled' ? '停用' : '启用';
    var hint = status === 'disabled' ? '停用后该账号不能登录，过去录入的人员和培训记录不会删除。' : '启用后该账号可以重新登录。';
    if (!confirm('确定' + action + '该注册账号吗？\n' + hint)) return;
    try {
      var formData = new FormData(); formData.append('user_id', id); formData.append('status', status);
      var result = await requestSettings('/api/admin/user/status', { method: 'POST', headers: authHeaders(), body: formData });
      if (typeof window.showAlert === 'function') window.showAlert('success', result.message || ('账号已' + action));
      if (typeof window.loadPendingUsers === 'function') window.loadPendingUsers();
    } catch (error) {
      if (typeof window.showAlert === 'function') window.showAlert('error', error.message || (action + '失败'));
    }
  };

  document.addEventListener('click', function (event) {
    if (!isMobile()) return;
    var changed = false;
    if (!event.target.closest('.company-combobox') && (state.recordCompanyOpen || state.pendingCompanyOpen || state.examCompanyOpen)) { state.recordCompanyOpen = false; state.pendingCompanyOpen = false; state.examCompanyOpen = false; changed = true; }
    if (!event.target.closest('.download-wrap') && state.downloadOpen) { state.downloadOpen = false; changed = true; }
    if (changed) render();
  });
  if (media.addEventListener) media.addEventListener('change', onBreakpointChange);
  else media.addListener(onBreakpointChange);
  onBreakpointChange();
}());
