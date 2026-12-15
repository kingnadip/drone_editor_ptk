import { ClipboardPaste, Clock, FileText, Loader2, RotateCcw, ScanSearch } from "lucide-react";
import { useMemo, useState } from "react";
import { countYoutubeUrls } from "../utils/format";

interface Props {
  text: string;
  onChange: (text: string) => void;
  onParse: () => void;
  onReset: () => void;
  parsing: boolean;
  parsedCount: number | null;
  rightsConfirmed: boolean;
  onRightsConfirmedChange: (checked: boolean) => void;
  maxChannelPlaylists: number;
  onMaxChannelPlaylistsChange: (value: number) => void;
  disabled?: boolean;
}

export default function ReportInput({ text, onChange, onParse, onReset, parsing, parsedCount, rightsConfirmed, onRightsConfirmedChange, maxChannelPlaylists, onMaxChannelPlaylistsChange, disabled }: Props) {
  const [pasteError, setPasteError] = useState<string | null>(null);
  const detected = useMemo(() => countYoutubeUrls(text), [text]);

  async function handlePaste() {
    setPasteError(null);
    try {
      const clip = await navigator.clipboard.readText();
      onChange(text ? `${text}\n${clip}` : clip);
    } catch {
      setPasteError("Browser menolak akses clipboard. Tekan Ctrl+V di area teks.");
    }
  }

  return (
    <section className="card wa-parser-card">
      <div className="card-header wa-parser-head">
        <h2 className="card-title wa-parser-title">
          <FileText className="h-5 w-5 text-navy-600" />
          1. Input Laporan
        </h2>
        <span className="badge bg-navy-50 text-navy-700">
          {parsedCount !== null ? `${parsedCount} entri diparsing` : "Menunggu input laporan"}
        </span>
      </div>
      <div className="wa-parser-body">
        <div className="wa-parser-input-column">
          <div className="wa-parser-field-heading">
            <label htmlFor="wa-report-input">Isi laporan WhatsApp</label>
            <span>Tempel teks lengkap, termasuk baris judul dan waktu yang relevan.</span>
          </div>
          <textarea
            id="wa-report-input"
            value={text}
            onChange={(e) => onChange(e.target.value)}
            disabled={disabled}
            spellCheck={false}
            placeholder="Tempel isi laporan WhatsApp di sini. URL video satuan dapat diproses dari laporan; URL channel/Streams atau playlist dikelola sebagai sumber pada Manajemen Sumber."
            className="input wa-parser-textarea resize-y"
            aria-label="Laporan WhatsApp dan URL YouTube"
          />
          <div className="wa-parser-char-count">
            <span>{text.length.toLocaleString("id-ID")} karakter</span>
            <span>{detected} URL ditemukan</span>
          </div>
        </div>
        <aside className="wa-parser-settings-column" aria-label="Pengaturan parsing laporan">
          <div className="wa-parser-flow-note">
            <ScanSearch className="wa-parser-flow-icon" />
            <div>
              <b>Alur pemrosesan laporan</b>
              <p>Parse → identifikasi → antrean → unduh → validasi file. URL video satuan diproses sebagai job laporan; URL channel/Streams dan playlist menjadi sumber induk. Status metadata, izin, antrean, unduhan, dan validasi dipantau terpisah. File tidak valid tidak diteruskan ke AI Analysis atau Transport Intelligence.</p>
            </div>
          </div>
          {pasteError && <p className="wa-parser-error">{pasteError}</p>}
          <div className="wa-parser-playlist-policy">
            <div><b>Batas playlist publik per channel</b><span>Batas per satu proses discovery playlist, bukan total kuota video atau harian API. Default 1.000; hasil diproses bertahap.</span></div>
            <input type="number" min={1} max={5000} step={100} value={maxChannelPlaylists} onChange={(event) => onMaxChannelPlaylistsChange(Math.max(1, Math.min(5000, Number(event.target.value || 1000))))} disabled={disabled || parsing} className="input" aria-label="Batas playlist per channel" />
          </div>
          <div className="wa-parser-discovery-note">
            <Clock className="wa-parser-discovery-icon" />
            <div><b>Discovery histori YouTube bertahap</b><p>Streams/live dan playlist dipindai 100 posisi per siklus. Cursor otomatis melanjutkan halaman berikutnya minimal setiap 10 menit sampai indeks publik selesai. Tidak ada batas kumulatif jumlah video pada inventaris aplikasi.</p></div>
          </div>
          <label className="wa-parser-rights">
            <input
              type="checkbox"
              className="wa-parser-rights-checkbox"
              checked={rightsConfirmed}
              onChange={(event) => onRightsConfirmedChange(event.target.checked)}
              disabled={disabled || parsing}
            />
            <span>
              <b>Saya pemilik video atau telah memperoleh izin/hak yang diperlukan</b>
              <span>Jika dicentang, URL terkait boleh masuk antrean unduhan otomatis. Jika tidak, video satuan menunggu persetujuan dan tidak diunduh. Setelah menyetujui, tekan Parse Data kembali.</span>
            </span>
          </label>
          <div className="wa-parser-actions">
            <button type="button" className="btn-secondary" onClick={handlePaste} disabled={disabled}>
              <ClipboardPaste className="h-4 w-4" /> Tempel
            </button>
            <button
              type="button"
              className="btn-primary"
              onClick={onParse}
              disabled={disabled || parsing || !text.trim()}
            >
              {parsing ? <Loader2 className="h-4 w-4 animate-spin" /> : <ScanSearch className="h-4 w-4" />}
              Parse Data
            </button>
            <button type="button" className="btn-ghost" onClick={onReset} disabled={disabled || parsing}>
              <RotateCcw className="h-4 w-4" /> Reset
            </button>
          </div>
        </aside>
      </div>
    </section>
  );
}
