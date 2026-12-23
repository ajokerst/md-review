/* MD Review (Rust): stands in for pywebview's injected bridge so the original page
   script runs unchanged. Each call posts {id, method, args} over wry's IPC channel;
   the host answers by calling window.__mdreviewResolve(id, ok, payload). */
(function(){
  if (window.pywebview && window.pywebview.api) return;
  var pending = {}, seq = 0;
  var METHODS = ['ping','startup','get_mermaid_js','open_external','set_setting',
                 'open_file','open_path','save_review','export_text','export_save'];
  function call(method, args){
    return new Promise(function(resolve, reject){
      var id = ++seq;
      pending[id] = {resolve: resolve, reject: reject};
      try {
        window.ipc.postMessage(JSON.stringify({id: id, method: method, args: args}));
      } catch (e) {
        delete pending[id];
        reject(e);
      }
    });
  }
  window.__mdreviewResolve = function(id, ok, payload){
    var p = pending[id];
    if (!p) return;
    delete pending[id];
    if (ok) p.resolve(payload);
    else p.reject(new Error(String(payload)));
  };
  var api = {};
  METHODS.forEach(function(m){
    api[m] = function(){ return call(m, Array.prototype.slice.call(arguments)); };
  });
  window.pywebview = {api: api};
  function ready(){ try { window.dispatchEvent(new Event('pywebviewready')); } catch (e) {} }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready);
  else ready();
})();
