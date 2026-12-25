const rows = await safeJson(rRes);
        const body = document.getElementById('resultsBody');
        body.innerHTML = rows.map((r, i) => `
          <tr>
            <td>${i + 1}</td>
            <td>${escapeHtml(r.student_name)}</td>
            <td>${escapeHtml(r.section_name)}</td>
            <td>${r.max_score ? `${r.score}/${r.max_score}` : r.score}</td>
            <td>${escapeHtml(r.comment)}</td>
          </tr>
        `).join('');
      } catch (err) {
        document.getElementById('adminMsg').textContent = "Natijalarni yuklashda xato: " + err.message;
      }
    }

    async function safeJson(res) {
      const text = await res.text();
      try {
        return JSON.parse(text);
      } catch {
        return { error: text.slice(0, 160) || `HTTP ${res.status}` };
      }
    }

    function handleUnauthorized(status) {
      if (status === 401) {
        adminToken = '';
        localStorage.removeItem('bs_admin_token');
        document.getElementById('adminPassInput').value = '';
        document.getElementById('adminLoginModal').style.display = 'flex';
        return true;
      }
      return false;
    }

    async function addSection() {
      const name = document.getElementById('newSectionName').value.trim();
      const msgEl = document.getElementById('adminMsg');
      if (!name) return;

      try {
        const res = await fetch('/api/sections', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Admin-Token': adminToken },
          body: JSON.stringify({ name })
        });
        const data = await safeJson(res);
        if (handleUnauthorized(res.status)) return;
        if (!res.ok) {
          msgEl.textContent = data.error || 'Xato';
          return;
        }
        document.getElementById('newSectionName').value = '';
        msgEl.textContent = `Bo'lim qo'shildi: ${data.name} (Ochiq)`;
        await refreshAll();
        await renderAdmin();
      } catch (err) {
        msgEl.textContent = "Server bilan aloqa xatosi: " + err.message;
      }
    }

    async function addQuestion() {
      const secId = document.getElementById('adminSectionSelect').value;
      const prompt = document.getElementById('qPrompt').value.trim();
      const answer = document.getElementById('qAnswer').value.trim();
      const fileInput = document.getElementById('qImage');
      const msgEl = document.getElementById('adminMsg');

      if (!secId || !prompt) {
        msgEl.textContent = "Bo'lim va masala matnini kiriting.";
        return;
      }

      const fd = new FormData();
      fd.append('section_id', secId);
      fd.append('prompt', prompt);
      fd.append('correct_answer', answer);
      if (fileInput.files[0]) fd.append('image', fileInput.files[0]);

      try {
        const res = await fetch('/api/questions', {
          method: 'POST',
          headers: { 'X-Admin-Token': adminToken },
          body: fd
        });
        const data = await safeJson(res);
        if (handleUnauthorized(res.status)) return;
        if (!res.ok) {
          msgEl.textContent = data.error || 'Xato';
          return;
        }
        document.getElementById('qPrompt').value = '';
        document.getElementById('qAnswer').value = '';
        fileInput.value = '';
        msgEl.textContent = "Masala qo'shildi.";
      } catch (err) {
        msgEl.textContent = "Server bilan aloqa xatosi: " + err.message;
      }
    }

    function openExamToggleModal() {
      if (!sections.length) {
        alert("Avval bo'lim qo'shing.");
        return;
      }
      const sel = document.getElementById('examToggleSelect');
      sel.innerHTML = sections.map(s =>
        `<option value="${s.id}">${escapeHtml(s.name)} — ${s.is_open ? 'Ochiq (yopish)' : "To'xtatilgan (ochish)"}</option>`
      ).join('');
      document.getElementById('examToggleModal').style.display = 'flex';
    }

    function closeExamToggleModal() {
      document.getElementById('examToggleModal').style.display = 'none';
    }

    async function confirmExamToggle() {
      const sectionId = Number(document.getElementById('examToggleSelect').value);
      try {
        const res = await fetch('/api/sections/toggle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Admin-Token': adminToken },
          body: JSON.stringify({ section_id: sectionId })
        });
        const data = await safeJson(res);
        closeExamToggleModal();
        if (handleUnauthorized(res.status)) return;
        if (!res.ok) {
          alert(data.error || 'Xato');
          return;
        }
        document.getElementById('adminMsg').textContent =
          `"${data.name}" holati: ${data.is_open ? 'Ochiq' : "To'xtatilgan"}`;
        await refreshAll();
        await renderAdmin();
      } catch (err) {
        closeExamToggleModal();
        alert("Server bilan aloqa xatosi: " + err.message);
      }
    }

    async function downloadPdf() {
      try {
        const res = await fetch('/api/report.pdf', {
          headers: { 'X-Admin-Token': adminToken }
        });
        if (handleUnauthorized(res.status)) return;
        if (!res.ok) {
          alert('PDF yuklashda xato');
          return;
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = 'bilimsinov-natijalar.pdf';
        a.click();
        URL.revokeObjectURL(url);
      } catch (err) {
        alert("PDF yuklashda xato: " + err.message);
      }
    }

    function escapeHtml(str) {
      return String(str || '').replace(/[&<>"']/g, m => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[m]));
    }

    document.getElementById('studentModeBtn').addEventListener('click', () => switchMode('student'));
    document.getElementById('adminModeBtn').addEventListener('click', openAdminLogin);
    document.getElementById('studentSectionSelect').addEventListener('change', onStudentSectionChange);
    document.getElementById('submitBtn').addEventListener('click', submitAnswers);
    document.getElementById('openExamToggleBtn').addEventListener('click', openExamToggleModal);
    document.getElementById('downloadPdfBtn').addEventListener('click', downloadPdf);
    document.getElementById('addSectionBtn').addEventListener('click', addSection);
    document.getElementById('addQuestionBtn').addEventListener('click', addQuestion);
    document.getElementById('cancelExamToggleBtn').addEventListener('click', closeExamToggleModal);
    document.getElementById('confirmExamToggleBtn').addEventListener('click', confirmExamToggle);
    document.getElementById('cancelAdminLoginBtn').addEventListener('click', closeAdminLogin);
    document.getElementById('submitAdminLoginBtn').addEventListener('click', submitAdminLogin);

    refreshAll().then(onStudentSectionChange);
  </script>
</body>
</html>
"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
