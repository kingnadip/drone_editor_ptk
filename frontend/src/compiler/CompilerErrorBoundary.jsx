import React from "react";

/** Prevent a compiler rendering exception from blanking the entire editor route. */
export default class CompilerErrorBoundary extends React.Component {
  constructor(props) { super(props); this.state = { error: null, info: null }; }
  static getDerivedStateFromError(error) { return { error }; }
  componentDidCatch(error, info) {
    this.setState({ info });
    try {
      const key = "dvc-last-render-error-v1";
      const entry = { at: new Date().toISOString(), message: String(error?.message || error), stack: String(error?.stack || "").slice(0, 12000), componentStack: String(info?.componentStack || "").slice(0, 12000) };
      window.sessionStorage.setItem(key, JSON.stringify(entry));
    } catch { /* Diagnostics must never block the fallback UI. */ }
  }
  render() {
    if (!this.state.error) return this.props.children;
    return <main role="alert" style={{minHeight:"60vh",padding:24,background:"#f4f6f8",color:"#172536",fontFamily:"Inter,system-ui,sans-serif"}}>
      <section style={{maxWidth:900,margin:"4vh auto",padding:24,background:"white",border:"1px solid #d8e0e7",borderRadius:14,boxShadow:"0 8px 28px #17253612"}}>
        <h2 style={{marginTop:0}}>Video Compiler mengalami kesalahan tampilan</h2>
        <p>Editor tidak dapat menyelesaikan proses render antarmuka. Proyek dan media di backend tidak dihapus. Muat ulang editor atau kembali ke daftar proyek; rincian teknis disimpan pada session browser untuk diagnosis.</p>
        <pre style={{whiteSpace:"pre-wrap",overflowWrap:"anywhere",padding:12,background:"#f3f5f7",borderRadius:8}}>{String(this.state.error?.message || this.state.error)}</pre>
        <div style={{display:"flex",gap:8,flexWrap:"wrap"}}>
          <button type="button" onClick={()=>this.setState({error:null,info:null})}>Coba render ulang</button>
          <button type="button" onClick={()=>window.location.reload()}>Muat ulang halaman</button>
          <button type="button" onClick={()=>{window.location.hash="#/";this.setState({error:null,info:null});}}>Kembali ke daftar proyek</button>
        </div>
      </section>
    </main>;
  }
}
