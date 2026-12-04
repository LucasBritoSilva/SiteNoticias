/* Edição de nichos.json pela API de conteúdo do GitHub.
 * O token é digitado pelo usuário e guardado só no localStorage deste navegador
 * (ver editar.html). Nada aqui contém token nem é enviado para outro lugar que não
 * api.github.com. */
(function (raiz) {
  "use strict";

  var API = "https://api.github.com";
  var ARQUIVO = "nichos.json";
  var BRANCH = "main";
  /* Limites de nichos.json: os mesmos de scripts/coleta.py. */
  var MAX_NICHOS = 10;
  var MAX_CONSULTAS_POR_NICHO = 5;
  var MAX_CONSULTAS_TOTAL = 30;
  var MAX_NOME = 100;
  var MAX_CONSULTA = 300;
  var MAX_CRITERIOS = 2000;
  var MAX_EXCLUIR = 20;
  var MAX_JANELA_DIAS = 7;

  function ErroApi(mensagem, status) {
    var e = new Error(mensagem);
    e.name = "ErroApi";
    e.status = status;
    return e;
  }

  function ErroConflito(atual) {
    var e = new Error(
      "O arquivo nichos.json mudou no GitHub desde que você abriu esta página. " +
        "Clique em “Recarregar do GitHub”, confira a lista e salve de novo."
    );
    e.name = "ErroConflito";
    e.atual = atual;
    return e;
  }

  function espacos(t) {
    return String(t == null ? "" : t).replace(/\s+/g, " ").trim();
  }

  /* Sem maiúsculas nem acentos, como normalizar_titulo do Python. */
  function chave(t) {
    return espacos(t).toLocaleLowerCase("pt-BR").normalize("NFD").replace(/\p{M}/gu, "");
  }

  /* Um item por linha (consultas, termos excluídos); remove vazios e repetidos. */
  function analisarLinhas(texto) {
    var vistos = {};
    var lista = [];
    String(texto || "").split(/\r?\n/).forEach(function (linha) {
      var t = espacos(linha);
      var k = t.toLocaleLowerCase("pt-BR");
      if (t && !vistos[k]) {
        vistos[k] = true;
        lista.push(t);
      }
    });
    return lista;
  }

  /* Converte uma entrada de nichos.json em { nome, consultas, criterios, excluir, janela_dias }.
   * O formato antigo (texto simples) vira um nicho com uma consulta: o termo entre aspas, que é
   * a mesma busca que o coletor fazia. Nada é descartado: entradas estranhas aparecem no editor
   * como estão, e a validação aponta o problema antes de salvar. */
  function paraNicho(item) {
    if (typeof item === "string") {
      var nome = espacos(item);
      return { nome: nome, consultas: nome ? ['"' + nome.replace(/"/g, " ").trim() + '"'] : [], criterios: "", excluir: [], janela_dias: null };
    }
    var o = item && typeof item === "object" && !Array.isArray(item) ? item : {};
    var lista = function (v) { return Array.isArray(v) ? v.map(function (x) { return typeof x === "string" ? x : String(x); }) : []; };
    return {
      nome: typeof o.nome === "string" ? o.nome : "",
      consultas: lista(o.consultas),
      criterios: typeof o.criterios === "string" ? o.criterios : "",
      excluir: lista(o.excluir),
      janela_dias: o.janela_dias == null ? null : o.janela_dias,
    };
  }

  function validarLista(lista) {
    if (!lista.length) throw new Error("Informe pelo menos um nicho.");
    if (lista.length > MAX_NICHOS) throw new Error("Use no máximo " + MAX_NICHOS + " nichos.");
    var vistos = {};
    var total = 0;
    lista.forEach(function (n, i) {
      var nome = espacos(n.nome);
      var rot = nome ? "Nicho “" + nome + "”: " : "Nicho " + (i + 1) + ": ";
      if (!nome) throw new Error(rot + "informe o nome.");
      if (nome.length > MAX_NOME) throw new Error(rot + "o nome deve ter até " + MAX_NOME + " caracteres.");
      if (vistos[chave(nome)]) throw new Error(rot + "nome repetido.");
      vistos[chave(nome)] = true;
      if (!n.consultas.length) throw new Error(rot + "informe pelo menos uma consulta.");
      if (n.consultas.length > MAX_CONSULTAS_POR_NICHO)
        throw new Error(rot + "use no máximo " + MAX_CONSULTAS_POR_NICHO + " consultas.");
      n.consultas.forEach(function (c) {
        if (c.length > MAX_CONSULTA) throw new Error(rot + "cada consulta deve ter até " + MAX_CONSULTA + " caracteres.");
        if (/(^|\s)when:\S+/i.test(c)) throw new Error(rot + "não use “when:” na consulta; use o campo de dias.");
        if ((c.match(/"/g) || []).length % 2) throw new Error(rot + "aspas sem par em: " + c);
        if ((c.match(/\(/g) || []).length !== (c.match(/\)/g) || []).length)
          throw new Error(rot + "parênteses sem par em: " + c);
      });
      total += n.consultas.length;
      if (n.criterios.trim().length > MAX_CRITERIOS)
        throw new Error(rot + "os critérios devem ter até " + MAX_CRITERIOS + " caracteres.");
      if (n.excluir.length > MAX_EXCLUIR) throw new Error(rot + "use no máximo " + MAX_EXCLUIR + " termos para excluir.");
      n.excluir.forEach(function (t) {
        if (t.length > MAX_NOME) throw new Error(rot + "cada termo excluído deve ter até " + MAX_NOME + " caracteres.");
      });
      var j = n.janela_dias;
      if (j != null && !(Number.isInteger(j) && j >= 1 && j <= MAX_JANELA_DIAS))
        throw new Error(rot + "os dias de busca devem ser um número inteiro de 1 a " + MAX_JANELA_DIAS + ".");
    });
    if (total > MAX_CONSULTAS_TOTAL)
      throw new Error("Use no máximo " + MAX_CONSULTAS_TOTAL + " consultas no total (hoje: " + total + ").");
  }

  /* Grava sempre no formato novo; campos opcionais vazios ficam de fora (exceto `excluir`). */
  function serializar(lista) {
    var nichos = lista.map(function (n) {
      var o = { nome: espacos(n.nome), consultas: n.consultas.map(espacos) };
      if (n.criterios && n.criterios.trim()) o.criterios = n.criterios.trim();
      o.excluir = n.excluir.map(espacos);
      if (n.janela_dias != null) o.janela_dias = n.janela_dias;
      return o;
    });
    return JSON.stringify({ nichos: nichos }, null, 2) + "\n";
  }

  function extrairLista(raw) {
    var dados = JSON.parse(raw);
    var lista = Array.isArray(dados) ? dados : dados && dados.nichos;
    if (!Array.isArray(lista)) throw new Error("nichos.json em formato inesperado.");
    return lista
      .filter(function (t) { return !(typeof t === "string" && !t.trim()); })
      .map(paraNicho);
  }

  /* "dono/repo" a partir de https://dono.github.io/repo/editar.html */
  function repoDaUrl(loc) {
    var host = String(loc.hostname || "");
    if (!/\.github\.io$/i.test(host)) return "";
    var dono = host.split(".")[0];
    var partes = String(loc.pathname || "").split("/").filter(Boolean);
    var repo = partes.length >= 2 ? partes[0] : host;
    return dono + "/" + repo;
  }

  function paraBase64(texto) {
    var bytes = new TextEncoder().encode(texto);
    var bin = "";
    bytes.forEach(function (b) { bin += String.fromCharCode(b); });
    return btoa(bin);
  }

  function deBase64(b64) {
    var bin = atob(String(b64).replace(/\s/g, ""));
    var bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return new TextDecoder("utf-8").decode(bytes);
  }

  function cabecalhos(token, comCorpo) {
    var h = { Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28" };
    if (token) h.Authorization = "Bearer " + token;
    if (comCorpo) h["Content-Type"] = "application/json";
    return h;
  }

  function mensagemHttp(status, corpo) {
    if (status === 401) return "Token recusado pelo GitHub (inválido ou expirado).";
    if (status === 403 || status === 404)
      return "Sem acesso. Confira o repositório e se o token tem permissão de Contents (leitura e escrita) neste repositório.";
    if (status === 409) return "Conflito ao gravar no GitHub.";
    return "O GitHub respondeu " + status + (corpo && corpo.message ? ": " + corpo.message : ".");
  }

  async function falha(resp) {
    var corpo = null;
    try { corpo = await resp.json(); } catch (e) { /* sem corpo JSON */ }
    return ErroApi(mensagemHttp(resp.status, corpo), resp.status);
  }

  function urlArquivo(repo) {
    return API + "/repos/" + repo + "/contents/" + ARQUIVO;
  }

  /* Lê o arquivo atual: { sha, raw, lista }. */
  async function lerArquivo(f, repo, token) {
    var resp = await f(urlArquivo(repo) + "?ref=" + BRANCH, { headers: cabecalhos(token), cache: "no-store" });
    if (!resp.ok) throw await falha(resp);
    var j = await resp.json();
    var raw = deBase64(j.content);
    return { sha: j.sha, raw: raw, lista: extrairLista(raw) };
  }

  /* Grava a lista. `baseRaw` é o conteúdo que a página carregou: se o arquivo no GitHub for
   * outro, não grava (não sobrescreve a mudança de outra pessoa). Se o GitHub devolver 409
   * porque a branch andou (ex.: o workflow fez commit no mesmo instante), lê o SHA de novo e
   * repete, desde que o arquivo continue igual ao que carregamos. */
  async function salvar(opc) {
    var f = opc.fetch;
    var esperar = opc.esperar || function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };
    if (typeof opc.baseRaw !== "string") throw new Error("Carregue a lista atual antes de salvar.");
    validarLista(opc.lista);
    var novoRaw = serializar(opc.lista);
    for (var tentativa = 1; tentativa <= 4; tentativa++) {
      var atual = await lerArquivo(f, opc.repo, opc.token);
      if (atual.raw !== opc.baseRaw) throw new ErroConflito(atual);
      if (atual.raw === novoRaw) return { raw: novoRaw, alterado: false };
      var resp = await f(urlArquivo(opc.repo), {
        method: "PUT",
        headers: cabecalhos(opc.token, true),
        body: JSON.stringify({
          message: "Atualiza nichos pela página",
          content: paraBase64(novoRaw),
          sha: atual.sha,
          branch: BRANCH,
        }),
      });
      if (resp.ok) return { raw: novoRaw, alterado: true };
      if (resp.status !== 409) throw await falha(resp);
      await esperar(tentativa * 700);
    }
    throw ErroApi("O GitHub continuou com conflito após várias tentativas. Tente de novo em instantes.", 409);
  }

  var Nichos = {
    analisarLinhas: analisarLinhas,
    paraNicho: paraNicho,
    validarLista: validarLista,
    serializar: serializar,
    extrairLista: extrairLista,
    repoDaUrl: repoDaUrl,
    paraBase64: paraBase64,
    deBase64: deBase64,
    lerArquivo: lerArquivo,
    salvar: salvar,
    MAX_NICHOS: MAX_NICHOS,
    MAX_CONSULTAS_POR_NICHO: MAX_CONSULTAS_POR_NICHO,
    MAX_CONSULTAS_TOTAL: MAX_CONSULTAS_TOTAL,
    MAX_JANELA_DIAS: MAX_JANELA_DIAS,
  };

  if (typeof module !== "undefined" && module.exports) module.exports = Nichos;
  else raiz.Nichos = Nichos;
})(typeof window !== "undefined" ? window : globalThis);
