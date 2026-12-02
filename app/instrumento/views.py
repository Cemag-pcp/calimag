from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from django.core.files.base import ContentFile
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_date
from django.core.paginator import Paginator
from django.db.models import OuterRef, Subquery, Exists, Count, Q, ExpressionWrapper, F, DateTimeField, DurationField, Value
from django.db.models.functions import Coalesce
from django.views.decorators.http import require_GET
from django.db import transaction
from django.utils import timezone

import base64
import csv
import datetime
import io
import json
import math
from datetime import timedelta

from app.cadastro.models import Instrumento, Funcionario, PontoCalibracao
from .models import FuncionarioInstrumento, AssinaturaFuncionarioInstrumento, StatusInstrumento, CertificadoCalibracao, StatusPontoCalibracao
from app.cadastro.models import Laboratorio

PMC_MAQUINAS_SOLDA_TIPO_TRECHO = 'solda'
PMC_GABARITO_TIPO = 'gabarito'


def _is_pmc_maquinas_solda(categoria):
	pmccat = (categoria or '').strip().lower()
	return pmccat in {'maquinas_solda', 'maquinas-de-solda', 'solda'}


def _is_pmc_fluxo_interno(categoria):
	"""Categorias cuja calibração/verificação é feita internamente, sem envio a
	laboratório externo: máquinas de solda e gabaritos. Usada para decidir qual regra
	de validade/pendência de análise aplicar (baseada na última análise de ponto, não
	no recebimento de laboratório).
	"""
	pmccat = (categoria or '').strip().lower()
	return _is_pmc_maquinas_solda(pmccat) or pmccat in {'gabaritos', 'gabarito'}


def _annotate_tem_reprovado(qs):
	"""Anota `tem_reprovado`: True quando algum ponto ativo do instrumento tem, na
	análise mais recente daquele ponto, resultado 'reprovado'. Isso cobre o caso de um
	instrumento que ainda está dentro do prazo de validade (data em dia) mas cuja
	última análise de certificado reprovou algum ponto.
	"""
	latest_analysis_per_ponto = StatusPontoCalibracao.objects.filter(
		ponto_calibracao=OuterRef('pk')
	).order_by('-data_criacao', '-id')

	pontos_reprovados = PontoCalibracao.objects.filter(
		instrumento=OuterRef('pk'),
		ativo=True,
	).annotate(
		ultimo_resultado=Subquery(latest_analysis_per_ponto.values('resultado')[:1])
	).filter(ultimo_resultado='reprovado')

	return qs.annotate(tem_reprovado=Exists(pontos_reprovados))


def _detect_csv_delimiter(sample_line):
	"""Infer the delimiter used in a CSV sample line."""
	if not sample_line:
		return ','
	candidates = [
		(',', sample_line.count(',')),
		(';', sample_line.count(';')),
		('\t', sample_line.count('\t')),
		('|', sample_line.count('|')),
	]
	delimiter, hits = max(candidates, key=lambda item: item[1])
	return delimiter if hits > 0 else ','


def _parse_csv_datetime(raw_value):
	"""Parse optional datetime/date strings into aware datetimes."""
	if not raw_value:
		return None
	if isinstance(raw_value, datetime.datetime):
		dt = raw_value
	else:
		string_value = str(raw_value).strip()
		if not string_value:
			return None
		dt = parse_datetime(string_value)
		if not dt:
			date_only = parse_date(string_value)
			if date_only:
				dt = datetime.datetime.combine(date_only, datetime.time())
		if not dt:
			return None
	if timezone.is_naive(dt):
		try:
			dt = timezone.make_aware(dt)
		except Exception:
			dt = timezone.make_aware(dt, timezone.get_current_timezone())
	return dt


def _apply_pmc_categoria_filter(queryset, categoria):
	"""Aplica filtro de categoria do menu PMC sobre tipo_instrumento.descricao."""
	pmccat = (categoria or '').strip().lower()
	if not pmccat:
		return queryset

	maquinas_q = Q(tipo_instrumento__descricao__icontains=PMC_MAQUINAS_SOLDA_TIPO_TRECHO)
	gabarito_q = Q(tipo_instrumento__descricao__icontains=PMC_GABARITO_TIPO)

	if _is_pmc_maquinas_solda(pmccat):
		return queryset.filter(maquinas_q)
	if pmccat in {'gabaritos', 'gabarito'}:
		return queryset.filter(gabarito_q)
	if pmccat in {'instrumentos', 'instrumento'}:
		return queryset.exclude(maquinas_q | gabarito_q)
	return queryset


@login_required
@require_GET
def instrumentos_descricoes_api(request):
	"""Retorna descricoes distintas para o filtro de informacao adicional do PMC."""
	qs = Instrumento.objects.filter(status='ativo').exclude(descricao__isnull=True).exclude(descricao__exact='')
	qs = _apply_pmc_categoria_filter(qs, request.GET.get('pmc_categoria'))
	descricoes = list(qs.order_by('descricao').values_list('descricao', flat=True).distinct())
	return JsonResponse({'descricoes': descricoes})


@login_required
@require_GET
def instrumentos_status_api(request):
	# Máquinas de solda e gabaritos são calibrados/verificados internamente, sem
	# envio a laboratório externo — por isso usam a regra baseada na última análise
	# de ponto, em vez da regra baseada em recebimento de laboratório.
	fluxo_interno = _is_pmc_fluxo_interno(request.GET.get('pmc_categoria'))

	qs = (
		Instrumento.objects
		.filter(status='ativo')
		.select_related('tipo_instrumento')
	)
	qs = _apply_pmc_categoria_filter(qs, request.GET.get('pmc_categoria'))

	# =========================
	# Filtros simples (DB)
	# =========================
	search = (request.GET.get('search') or '').strip()
	if search:
		qs = qs.filter(Q(codigo__icontains=search) | Q(descricao__icontains=search))

	info_adic_search = (request.GET.get('info_adic') or '').strip()
	if info_adic_search:
		qs = qs.filter(descricao__icontains=info_adic_search)

	func_search = (request.GET.get('funcionario') or '').strip()
	if func_search:
		func_subquery = StatusInstrumento.objects.filter(
			instrumento=OuterRef('pk')
		).filter(
			Q(funcionario__nome__icontains=func_search) |
			Q(funcionario__matricula__icontains=func_search)
		)
		qs = qs.filter(Exists(func_subquery))

	setor_search = (request.GET.get('setor') or '').strip()

	tipo_id = request.GET.get('tipo_id')
	if tipo_id and tipo_id.isdigit():
		qs = qs.filter(tipo_instrumento_id=int(tipo_id))

	tipo_text = (request.GET.get('tipo') or '').strip()
	if tipo_text:
		qs = qs.filter(tipo_instrumento__descricao__icontains=tipo_text)

	instrumento_controlado = (request.GET.get('instrumento_controlado') or '').lower()
	if instrumento_controlado in {'1', 'true', 'sim', 'yes'}:
		qs = qs.filter(instrumento_controlado=True)
	elif instrumento_controlado in {'0', 'false', 'nao', 'no'}:
		qs = qs.filter(instrumento_controlado=False)

	ids_param = request.GET.get('instrumento_id') or request.GET.get('instrumentos')
	if ids_param:
		ids = [int(i) for i in ids_param.split(',') if i.strip().isdigit()]
		if ids:
			qs = qs.filter(id__in=ids)

	# =========================
	# Subqueries
	# =========================
	latest_status = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk')
	).order_by('-data_entrega', '-id')

	last_envio = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk'),
		tipo_status__istartswith='Enviado ao laboratório'
	).order_by('-data_entrega', '-id')

	last_recebimento = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk'),
		tipo_status__istartswith='Recebido do laborat',
		data_emissao_certificado__isnull=False
	).order_by('-data_emissao_certificado', '-id')

	latest_cert = CertificadoCalibracao.objects.filter(
		status__instrumento=OuterRef('pk')
	).order_by('-data_criacao')
	latest_analysis = StatusPontoCalibracao.objects.filter(
		ponto_calibracao__instrumento=OuterRef('pk')
	).order_by('-data_criacao', '-id')

	qs = qs.annotate(
		status_tipo=Subquery(latest_status.values('tipo_status')[:1]),
		status_funcionario=Subquery(latest_status.values('funcionario__nome')[:1]),
		status_funcionario_id=Subquery(latest_status.values('funcionario_id')[:1]),
		status_funcionario_setor=Subquery(latest_status.values('funcionario__setor__nome')[:1]),
		status_entrega=Subquery(latest_status.values('data_entrega')[:1]),
		status_devolucao=Subquery(latest_status.values('data_devolucao')[:1]),
		status_recebimento=Subquery(latest_status.values('data_recebimento')[:1]),

		last_envio_data=Subquery(last_envio.values('data_entrega')[:1]),
		last_recebimento_data=Subquery(
			last_recebimento.values('data_emissao_certificado')[:1]
		),

		ultimo_certificado_link=Subquery(latest_cert.values('link')[:1]),

		total_pontos=Count(
			'pontos_calibracao',
			filter=Q(pontos_calibracao__ativo=True),
			distinct=True
		),
		ultima_analise_data=Subquery(latest_analysis.values('data_criacao')[:1]),
	)
	qs = _annotate_tem_reprovado(qs)

	fallback_date = timezone.make_aware(datetime.datetime(1900, 1, 1))
	if fluxo_interno:
		qs = qs.annotate(
			pontos_analisados_count=Count(
				'pontos_calibracao',
				filter=Q(
					pontos_calibracao__ativo=True,
					pontos_calibracao__status_pontos__isnull=False,
				),
				distinct=True
			),
			valid_until=ExpressionWrapper(
				F('ultima_analise_data') + ExpressionWrapper(
					F('periodicidade_calibracao') * Value(datetime.timedelta(days=1)),
					output_field=DurationField()
				),
				output_field=DateTimeField()
			),
		)
	else:
		qs = qs.annotate(
			pontos_analisados_count=Count(
				'pontos_calibracao__status_pontos',
				filter=Q(
					pontos_calibracao__status_pontos__data_criacao__gte=Coalesce(
						F('last_envio_data'),
						Value(fallback_date)
					)
				),
				distinct=True
			),
			valid_until=ExpressionWrapper(
				F('last_recebimento_data') + ExpressionWrapper(
					F('periodicidade_calibracao') * Value(datetime.timedelta(days=1)),
					output_field=DurationField()
				),
				output_field=DateTimeField()
			),
		)

	if setor_search:
		qs = qs.filter(
			status_tipo__istartswith='Entregue ao funcion',
			status_devolucao__isnull=True,
			status_funcionario_setor__icontains=setor_search
		)

	situacao = (request.GET.get('situacao') or '').strip().lower()
	if situacao:
		if situacao in {'entregue', 'entregue_ao_funcionario', 'entregue_funcionario'}:
			qs = qs.filter(
				status_tipo__istartswith='Entregue ao funcion',
				status_devolucao__isnull=True
			)
		elif situacao in {'enviado', 'enviado_laboratorio', 'enviado_ao_laboratorio'}:
			qs = qs.filter(
				status_tipo__istartswith='Enviado ao laborat',
				status_recebimento__isnull=True
			)
		elif situacao in {'recebido', 'recebido_laboratorio', 'recebido_da_calibracao'}:
			qs = qs.filter(
				status_tipo__istartswith='Recebido do laborat'
			)
		elif situacao == 'sem_designacao':
			open_entregue = StatusInstrumento.objects.filter(
				instrumento=OuterRef('pk'),
				tipo_status__istartswith='Entregue ao funcion',
				data_devolucao__isnull=True
			)
			qs = qs.filter(~Exists(open_entregue))

	status_calibracao = (request.GET.get('status_calibracao') or '').strip().lower()
	if status_calibracao:
		today = timezone.now().date()
		if status_calibracao == 'em_dia':
			qs = qs.filter(valid_until__date__gt=today + timedelta(days=15))
		elif status_calibracao == 'a_calibrar':
			qs = qs.filter(
				valid_until__date__gte=today,
				valid_until__date__lte=today + timedelta(days=15)
			)
		elif status_calibracao == 'atrasado':
			qs = qs.filter(valid_until__date__lt=today)
		elif status_calibracao == 'sem_analise':
			if fluxo_interno:
				qs = qs.filter(
					Q(valid_until__isnull=True) |
					Q(
						total_pontos__gt=0,
						pontos_analisados_count__lt=F('total_pontos')
					)
				)
			else:
				qs = qs.filter(
					Q(valid_until__isnull=True) |
					Q(
						last_recebimento_data__isnull=False,
						total_pontos__gt=0,
						pontos_analisados_count__lt=F('total_pontos')
					)
				)
		elif status_calibracao == 'reprovado':
			qs = qs.filter(tem_reprovado=True)

	pendencias_pontos = (request.GET.get('pendencias_pontos') or '').strip().lower()
	if pendencias_pontos in {'1', 'true', 'sim', 'yes'}:
		qs = qs.filter(
			total_pontos__gt=0,
			pontos_analisados_count__lt=F('total_pontos')
		)

	validade_inicio = request.GET.get('validade_inicio')
	validade_fim = request.GET.get('validade_fim')

	if validade_inicio:
		start_date = parse_date(validade_inicio)
		if start_date:
			qs = qs.filter(valid_until__date__gte=start_date)

	if validade_fim:
		end_date = parse_date(validade_fim)
		if end_date:
			qs = qs.filter(valid_until__date__lte=end_date)

	# =========================
	# Paginação
	# =========================
	page = int(request.GET.get('page', 1) or 1)
	per_page = max(1, min(int(request.GET.get('per_page', 15) or 15), 200))

	paginator = Paginator(qs.order_by(F('valid_until').asc(nulls_last=True), 'codigo'), per_page)
	page_obj = paginator.get_page(page)

	today = timezone.now().date()

	items = []
	pending_analysis_count = 0

	for inst in page_obj.object_list:

		# =========================
		# REGRA CORRETA DOS PONTOS
		# =========================
		if inst.total_pontos == 0:
			pontos_ok = True
		else:
			pontos_ok = (inst.pontos_analisados_count or 0) >= inst.total_pontos

		if not pontos_ok:
			pending_analysis_count += 1

		last_recebimento = inst.ultima_analise_data if fluxo_interno else inst.last_recebimento_data
		valid_until = (
			last_recebimento + timedelta(days=inst.periodicidade_calibracao)
			if last_recebimento else None
		)

		if last_recebimento and not pontos_ok and inst.total_pontos > 0:
			calibration_status = 'sem_analise'
		elif valid_until and valid_until.date() >= today:
			days_to_expire = (valid_until.date() - today).days
			if days_to_expire <= 15:
				calibration_status = 'a_calibrar'
			else:
				calibration_status = 'em_dia'
		elif valid_until:
			calibration_status = 'atrasado'
		else:
			calibration_status = 'sem_analise'

		items.append({
			'id': inst.id,
			'codigo': inst.codigo,
			'descricao': inst.descricao,
			'tipo': inst.tipo_instrumento.descricao if inst.tipo_instrumento else '',
			'instrumento_controlado': inst.instrumento_controlado,
			'reprovado': bool(inst.tem_reprovado),
			'total_pontos': inst.total_pontos,
			'data_ultimo_envio': inst.last_envio_data.isoformat() if inst.last_envio_data else None,
			'primeiro_envio': inst.last_envio_data is None,
			'status': inst.status_tipo,
			'pontos_ultima_calibracao_analisados': pontos_ok,
			'valid_until': valid_until.isoformat() if valid_until else None,
			'ultima_calibracao': last_recebimento.isoformat() if last_recebimento else None,
			'calibration_status': calibration_status,
			'ultimo_certificado': inst.ultimo_certificado_link,
			'periodicidade_calibracao': inst.periodicidade_calibracao,
			'status_obj': {
				'funcionario': inst.status_funcionario,
				'funcionario_id': inst.status_funcionario_id,
				'funcionario_setor': inst.status_funcionario_setor,
				'data_entrega': inst.status_entrega.isoformat() if inst.status_entrega else None,
				'data_devolucao': inst.status_devolucao.isoformat() if inst.status_devolucao else None,
				'data_recebimento': inst.status_recebimento.isoformat() if inst.status_recebimento else None,
				'tipo_status': inst.status_tipo,
			}
		})

	return JsonResponse({
		'instrumentos': items,
		'pending_analysis': {
			'has_pending': pending_analysis_count > 0,
			'count': pending_analysis_count,
		},
		'pagination': {
			'page': page_obj.number,
			'pages': paginator.num_pages,
			'total': paginator.count,
			'has_next': page_obj.has_next(),
			'has_previous': page_obj.has_previous(),
			'per_page': per_page,
		}
	})


@login_required
@require_GET
def indicadores_dashboard(request):
	"""Retorna agregados para cards de indicadores da home.
	Apenas instrumentos com instrumento_controlado=True entram nos cálculos,
	e apenas os que estão atualmente com algum funcionário (em operação) —
	ou seja, 'Em calibração' sempre retorna 0 neste escopo, já que um
	instrumento em laboratório não está com funcionário.
	"""
	fluxo_interno = _is_pmc_fluxo_interno(request.GET.get('pmc_categoria'))

	# ===== INSTRUMENTOS ATIVOS E CONTROLADOS =====
	active_instrumentos = Instrumento.objects.filter(
		status='ativo',
		instrumento_controlado=True
	)
	active_instrumentos = _apply_pmc_categoria_filter(
		active_instrumentos,
		request.GET.get('pmc_categoria')
	)

	latest_status_qs = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk')
	).order_by('-data_entrega', '-id')

	last_envio_qs = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk'),
		tipo_status__istartswith='Enviado ao laboratório'
	).order_by('-data_entrega', '-id')

	last_recebimento_qs = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk'),
		tipo_status__istartswith='Recebido do laborat',
		data_emissao_certificado__isnull=False
	).order_by('-data_emissao_certificado', '-id')
	ultima_analise_qs = StatusPontoCalibracao.objects.filter(
		ponto_calibracao__instrumento=OuterRef('pk')
	).order_by('-data_criacao', '-id')


	instrumentos_data_all = list(
		active_instrumentos.annotate(
			ultimo_status_tipo=Subquery(latest_status_qs.values('tipo_status')[:1]),
			ultimo_status_devolucao=Subquery(latest_status_qs.values('data_devolucao')[:1]),
			ultimo_status_recebimento=Subquery(last_recebimento_qs.values('data_emissao_certificado')[:1]),
			ultimo_envio_data=Subquery(last_envio_qs.values('data_entrega')[:1]),
			ultima_analise_data=Subquery(ultima_analise_qs.values('data_criacao')[:1]),
		).values(
			'id',
			'ultimo_status_tipo',
			'ultimo_status_devolucao',
			'ultimo_status_recebimento',
			'ultimo_envio_data',
			'ultima_analise_data',
			'periodicidade_calibracao'
		)
	)

	# Restringe aos instrumentos atualmente com algum funcionário (em operação)
	instrumentos_data = [
		inst for inst in instrumentos_data_all
		if (inst.get('ultimo_status_tipo') or '').lower().startswith('entregue ao funcionário')
		and inst.get('ultimo_status_devolucao') is None
	]
	operacao_ids = [inst['id'] for inst in instrumentos_data]

	# ===== CONTADORES DE INSTRUMENTOS =====
	instrumentos_operacao = 0
	instrumentos_calibracao = 0
	instrumentos_atraso = 0
	instrumento_envio_map = {}
	today = timezone.now().date()

	for inst in instrumentos_data:
		tipo_status = (inst.get('ultimo_status_tipo') or '').lower()
		data_devolucao = inst.get('ultimo_status_devolucao')
		data_recebimento = inst.get('ultimo_status_recebimento')

		if tipo_status.startswith('entregue ao funcionário') and data_devolucao is None:
			instrumentos_operacao += 1

		if not fluxo_interno and tipo_status.startswith('enviado ao laboratório') and data_recebimento is None:
			instrumentos_calibracao += 1

		instrumento_envio_map[inst['id']] = inst.get('ultimo_envio_data')
		base_calibracao = inst.get('ultima_analise_data') if fluxo_interno else data_recebimento
		if base_calibracao:
			periodicidade = inst.get('periodicidade_calibracao') or 0
			valid_until = (base_calibracao + timedelta(days=periodicidade)).date()
			if valid_until < today:
				instrumentos_atraso += 1

	# ===== PONTOS DE CALIBRAÇÃO (APENAS DE INSTRUMENTOS EM OPERAÇÃO) =====
	ultima_analise_ponto_qs = StatusPontoCalibracao.objects.filter(
		ponto_calibracao=OuterRef('pk')
	).order_by('-data_criacao')

	active_points = PontoCalibracao.objects.filter(
		ativo=True,
		instrumento__status='ativo',
		instrumento__instrumento_controlado=True,
		instrumento_id__in=operacao_ids
	).annotate(
		ultima_analise_data=Subquery(ultima_analise_ponto_qs.values('data_criacao')[:1])
	).values('instrumento_id', 'ultima_analise_data')

	instrumentos_pendentes_ids = set()
	for ponto in active_points:
		last_envio = instrumento_envio_map.get(ponto['instrumento_id'])
		last_analysis = ponto.get('ultima_analise_data')

		if fluxo_interno:
			pendente = last_analysis is None
		elif last_envio:
			pendente = not (last_analysis and last_analysis >= last_envio)
		else:
			pendente = last_analysis is None

		if pendente:
			instrumentos_pendentes_ids.add(ponto['instrumento_id'])

	# Conta instrumentos distintos com ao menos um ponto pendente, não pontos
	pendentes_pontos = len(instrumentos_pendentes_ids)

	# ===== REPROVADOS =====
	# Não se restringe a instrumentos "em operação": um instrumento pode estar
	# com validade em dia (pela data) mas ter sido reprovado na última análise
	# de certificado, e precisa aparecer aqui independente de quem o possui.
	instrumentos_reprovados = _annotate_tem_reprovado(active_instrumentos).filter(
		tem_reprovado=True
	).count()

	return JsonResponse({
		'pontos_pendentes': pendentes_pontos,
		'instrumentos_operacao': instrumentos_operacao,
		'instrumentos_calibracao': instrumentos_calibracao,
		'instrumentos_atraso': instrumentos_atraso,
		'instrumentos_reprovados': instrumentos_reprovados,
	})


@login_required
@require_GET
def instrumentos_disponiveis(request):
	"""Lista instrumentos ativos que não estão entregues a nenhum funcionário."""
	search = (request.GET.get('search') or '').strip()

	open_status = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk'),
		tipo_status__istartswith='Entregue ao funcionário',
		data_devolucao__isnull=True
	)

	at_lab_status = StatusInstrumento.objects.filter(
		instrumento=OuterRef('pk'),
		tipo_status__istartswith='Enviado ao laboratório',
		data_recebimento__isnull=True
	)

	open_posse = FuncionarioInstrumento.objects.filter(
		instrumento=OuterRef('pk'),
		ativo=True,
		data_fim__isnull=True
	)

	qs = (
		Instrumento.objects
		.filter(status='ativo')
		.annotate(
			has_open_status=Exists(open_status),
			has_at_lab=Exists(at_lab_status),
			has_open_posse=Exists(open_posse)
		)
		.filter(has_open_status=False, has_at_lab=False, has_open_posse=False)
	)

	if search:
		qs = qs.filter(Q(codigo__icontains=search) | Q(descricao__icontains=search))

	try:
		page = int(request.GET.get('page', 1))
	except Exception:
		page = 1

	try:
		per_page = int(request.GET.get('per_page', 50))
	except Exception:
		per_page = 50
	per_page = max(1, min(per_page, 200))

	paginator = Paginator(qs.order_by('codigo'), per_page)
	page_obj = paginator.get_page(page)

	data = [
		{
			'id': inst.id,
			'codigo': inst.codigo,
			'descricao': inst.descricao,
			'tipo': inst.tipo_instrumento.descricao if inst.tipo_instrumento else '',
		}
		for inst in page_obj.object_list
	]

	return JsonResponse({
		'instrumentos': data,
		'pagination': {
			'page': page_obj.number,
			'pages': paginator.num_pages or 1,
			'total': paginator.count,
			'has_next': page_obj.has_next(),
			'has_previous': page_obj.has_previous(),
			'per_page': per_page,
		}
	})


@login_required
@require_GET
def historico_instrumento(request, instrumento_id):
	"""Retorna o histórico de status do instrumento."""
	instrumento = get_object_or_404(Instrumento, pk=instrumento_id)
	historico = _montar_historico_instrumento(instrumento)
	if historico:
		historico[0]['undoable'] = True
	for item in historico[1:]:
		item['undoable'] = False
	return JsonResponse({'instrumento_id': instrumento.id, 'historico': historico})


def _montar_historico_instrumento(instrumento):
	"""Monta a linha do tempo (StatusInstrumento + StatusPontoCalibracao) de um instrumento,
	mais recente primeiro. Usado tanto para exibir o histórico quanto para validar qual
	etapa pode ser desfeita (deve ser sempre a primeira da lista).
	"""
	historico = []

	status_list = StatusInstrumento.objects.filter(instrumento=instrumento).order_by('-data_entrega')
	for status in status_list:
		data = status.data_entrega
		if status.data_recebimento:
			data = status.data_recebimento
		if status.data_devolucao and (not data or status.data_devolucao > data):
			data = status.data_devolucao
		historico.append({
			'id': status.id,
			'tipo': 'status_instrumento',
			'tipo_status': status.tipo_status or '',
			'data': data.isoformat() if data else None,
			'descricao': status.tipo_status or ''
		})

	analises = StatusPontoCalibracao.objects.filter(
		ponto_calibracao__instrumento=instrumento
	).select_related('ponto_calibracao').order_by('-data_criacao')
	for analise in analises:
		resultado = analise.resultado or 'sem resultado'
		ponto_desc = analise.ponto_calibracao.descricao or f'Ponto {analise.ponto_calibracao.sequencia}'
		historico.append({
			'id': analise.id,
			'tipo': 'analise_ponto',
			'data': analise.data_criacao.isoformat(),
			'descricao': f'Análise de ponto: {ponto_desc} — {resultado.capitalize()}'
		})

	historico.sort(key=lambda x: x['data'] or '', reverse=True)
	return historico


@login_required
@require_http_methods(["POST"])
def desfazer_etapa_instrumento(request):
	"""Desfaz a etapa mais recente do histórico de um instrumento, revertendo todos os
	efeitos colaterais que aquela ação originalmente causou (reabre o status/posse que
	ela havia fechado), e apaga o registro da etapa em si.

	Recebe JSON: { instrumento_id, tipo: 'status_instrumento'|'analise_ponto', id }

	Só é permitido desfazer a etapa que está no topo do histórico (a mais recente); isso
	evita desfazer um passo "no meio" da linha do tempo, o que deixaria estados
	inconsistentes para trás.
	"""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			return JsonResponse({'success': False, 'message': 'JSON inválido'}, status=400)

		instrumento_id = data.get('instrumento_id')
		tipo = data.get('tipo')
		item_id = data.get('id')
		if not instrumento_id or not tipo or not item_id:
			return JsonResponse({'success': False, 'message': '`instrumento_id`, `tipo` e `id` são obrigatórios'}, status=400)

		instrumento = get_object_or_404(Instrumento, pk=instrumento_id)

		with transaction.atomic():
			historico = _montar_historico_instrumento(instrumento)
			if not historico:
				return JsonResponse({'success': False, 'message': 'Instrumento não possui histórico.'}, status=400)

			topo = historico[0]
			if topo['tipo'] != tipo or str(topo['id']) != str(item_id):
				return JsonResponse({
					'success': False,
					'message': 'Essa etapa não é mais a mais recente do histórico (a tela pode estar desatualizada). Atualize e tente novamente.'
				}, status=409)

			if tipo == 'analise_ponto':
				analise = get_object_or_404(StatusPontoCalibracao, pk=item_id, ponto_calibracao__instrumento=instrumento)
				analise.delete()
				return JsonResponse({'success': True, 'message': 'Análise de ponto desfeita com sucesso.'})

			if tipo != 'status_instrumento':
				return JsonResponse({'success': False, 'message': 'Tipo de etapa desconhecido.'}, status=400)

			status = get_object_or_404(StatusInstrumento, pk=item_id, instrumento=instrumento)
			tipo_status = (status.tipo_status or '').strip()
			tipo_status_lower = tipo_status.lower()

			if tipo_status_lower.startswith('enviado ao laborat'):
				# reabre o(s) status que este envio havia fechado (mesma data_devolucao == data_entrega deste envio)
				StatusInstrumento.objects.filter(
					instrumento=instrumento,
					data_devolucao=status.data_entrega,
				).exclude(pk=status.pk).update(data_devolucao=None)
				# reativa a posse que este envio havia encerrado
				FuncionarioInstrumento.objects.filter(
					instrumento=instrumento,
					data_fim=status.data_entrega,
					ativo=False,
				).update(ativo=True, data_fim=None)
				status.delete()
				return JsonResponse({'success': True, 'message': 'Envio ao laboratório desfeito; status anterior reaberto.'})

			if tipo_status_lower.startswith('recebido do laborat'):
				# reabre o envio que este recebimento havia fechado
				envio_fechado = StatusInstrumento.objects.filter(
					instrumento=instrumento,
					tipo_status__istartswith='Enviado ao laborat',
					data_recebimento=status.data_recebimento,
				).exclude(data_recebimento__isnull=True).order_by('-data_entrega').first()
				if envio_fechado:
					envio_fechado.data_recebimento = None
					envio_fechado.data_devolucao = None
					envio_fechado.save(update_fields=['data_recebimento', 'data_devolucao'])
				status.delete()  # cascade apaga o CertificadoCalibracao vinculado
				return JsonResponse({'success': True, 'message': 'Recebimento do laboratório desfeito; envio anterior reaberto (certificado removido).'})

			if tipo_status_lower.startswith('entregue ao funcion'):
				# remove a posse criada junto com esta entrega
				FuncionarioInstrumento.objects.filter(
					instrumento=instrumento,
					data_inicio=status.data_entrega,
					ativo=True,
				).delete()
				# se essa entrega tiver fechado algum status anterior, reabre
				StatusInstrumento.objects.filter(
					instrumento=instrumento,
					data_devolucao=status.data_entrega,
				).exclude(pk=status.pk).update(data_devolucao=None)
				status.delete()
				return JsonResponse({'success': True, 'message': 'Entrega ao funcionário desfeita.'})

			if tipo_status_lower.startswith('devolvido pelo funcion'):
				# reabre a posse que esta devolução havia encerrado
				FuncionarioInstrumento.objects.filter(
					instrumento=instrumento,
					data_fim=status.data_entrega,
					ativo=False,
				).update(ativo=True, data_fim=None)
				# reabre o status "Entregue ao funcionário" que esta devolução havia fechado
				StatusInstrumento.objects.filter(
					instrumento=instrumento,
					tipo_status__istartswith='Entregue ao funcion',
					data_devolucao=status.data_entrega,
				).update(data_devolucao=None)
				status.delete()
				return JsonResponse({'success': True, 'message': 'Devolução desfeita; posse anterior reativada.'})

			return JsonResponse({
				'success': False,
				'message': f'Não sei como desfazer o tipo de etapa "{tipo_status}". Corrija manualmente.'
			}, status=400)
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)


@login_required
@require_GET
def ultimo_responsavel_pre_envio(request, instrumento_id):
	"""Retorna o último funcionário responsável antes do envio mais recente ao laboratório."""
	instrumento = get_object_or_404(Instrumento, pk=instrumento_id)
	last_envio = StatusInstrumento.objects.filter(
		instrumento=instrumento,
		tipo_status__istartswith='Enviado ao laboratório'
	).order_by('-data_entrega').first()
	if not last_envio:
		return JsonResponse({'success': True, 'responsavel': None})

	posse_qs = FuncionarioInstrumento.objects.filter(
		instrumento=instrumento,
		funcionario__isnull=False,
		data_fim__isnull=False
	)
	posse = posse_qs.filter(data_fim=last_envio.data_entrega).order_by('-data_inicio').first()
	if not posse:
		posse = posse_qs.filter(data_fim__lte=last_envio.data_entrega).order_by('-data_fim').first()
	if not posse:
		return JsonResponse({'success': True, 'responsavel': None})

	resp_data = {
		'posse_id': posse.id,
		'funcionario_id': posse.funcionario.id,
		'funcionario_nome': posse.funcionario.nome,
		'funcionario_matricula': posse.funcionario.matricula,
		'instrumento_id': instrumento.id,
		'instrumento_codigo': instrumento.codigo,
		'instrumento_descricao': instrumento.descricao,
		'data_inicio': posse.data_inicio.isoformat() if posse.data_inicio else None,
		'data_fim': posse.data_fim.isoformat() if posse.data_fim else None,
	}
	return JsonResponse({'success': True, 'responsavel': resp_data})

@login_required
@require_GET
def entregas_api(request):
	"""Retorna lista paginada de entregas com filtros opcionais."""
	entregas = FuncionarioInstrumento.objects.select_related('funcionario', 'instrumento').order_by('-data_inicio')
	status_filter = (request.GET.get('status') or '').strip().lower()
	if status_filter == 'ativo':
		entregas = entregas.filter(ativo=True)
	elif status_filter == 'finalizado':
		entregas = entregas.filter(ativo=False)

	search = (request.GET.get('search') or '').strip()
	if search:
		entregas = entregas.filter(
			Q(funcionario__nome__icontains=search) |
			Q(funcionario__matricula__icontains=search) |
			Q(instrumento__codigo__icontains=search) |
			Q(instrumento__descricao__icontains=search) |
			Q(observacoes__icontains=search)
		)

	try:
		page = int(request.GET.get('page', 1))
	except (TypeError, ValueError):
		page = 1
	try:
		per_page = int(request.GET.get('per_page', 15))
	except (TypeError, ValueError):
		per_page = 15
	per_page = max(1, min(per_page, 200))

	paginator = Paginator(entregas, per_page)
	page_obj = paginator.get_page(page)

	data = []
	for e in page_obj.object_list:
		data.append({
			'id': e.id,
			'funcionario_id': e.funcionario.id if e.funcionario else None,
			'funcionario': e.funcionario.nome if e.funcionario else '',
			'funcionario_matricula': e.funcionario.matricula if e.funcionario else '',
			'instrumento_id': e.instrumento.id if e.instrumento else None,
			'instrumento_codigo': e.instrumento.codigo if e.instrumento else '',
			'instrumento_descricao': e.instrumento.descricao if e.instrumento else '',
			'data_inicio': e.data_inicio.isoformat() if e.data_inicio else None,
			'data_fim': e.data_fim.isoformat() if e.data_fim else None,
			'ativo': e.ativo,
			'observacoes': e.observacoes or '',
		})

	return JsonResponse({
		'entregas': data,
		'pagination': {
			'page': page_obj.number,
			'pages': paginator.num_pages or 1,
			'total': paginator.count,
			'has_next': page_obj.has_next(),
			'has_previous': page_obj.has_previous(),
			'per_page': per_page,
		}
	})


@login_required
@require_http_methods(["POST"])
def import_entregas_csv(request):
	"""Importa entregas históricas via CSV (instrumento x matrícula)."""
	upload = request.FILES.get('file')
	if not upload:
		return JsonResponse({'success': False, 'message': 'Envie um arquivo CSV no campo "file".'}, status=400)

	try:
		raw_bytes = upload.read()
	except Exception:
		return JsonResponse({'success': False, 'message': 'Não foi possível ler o arquivo enviado.'}, status=400)

	if not raw_bytes:
		return JsonResponse({'success': False, 'message': 'O arquivo enviado está vazio.'}, status=400)

	decoded = None
	for encoding in ('utf-8-sig', 'utf-8', 'latin-1'):
		try:
			decoded = raw_bytes.decode(encoding)
			break
		except UnicodeDecodeError:
			continue
	if decoded is None:
		return JsonResponse({'success': False, 'message': 'Não foi possível decodificar o arquivo. Utilize UTF-8 ou Latin-1.'}, status=400)

	lines = decoded.splitlines()
	sample_line = next((line for line in lines if line.strip()), '')
	delimiter = _detect_csv_delimiter(sample_line)
	reader = csv.reader(io.StringIO(decoded), delimiter=delimiter)

	header_row = None
	header_line = 0
	for row in reader:
		if not row or not any((cell or '').strip() for cell in row):
			continue
		header_row = row
		header_line = reader.line_num
		break

	if header_row is None:
		return JsonResponse({'success': False, 'message': 'Nenhuma linha válida encontrada no arquivo.'}, status=400)

	normalized_header = [cell.strip().lower() for cell in header_row]
	instrument_aliases = {'instrumento', 'codigo', 'instrumento_codigo', 'codigo_instrumento'}
	matricula_aliases = {'matricula', 'matricula_funcionario', 'funcionario', 'matricula_colaborador'}
	data_aliases = {'data', 'data_inicio', 'data_entrega'}
	obs_aliases = {'observacoes', 'observação', 'obs'}
	has_header = bool(instrument_aliases.intersection(normalized_header) and matricula_aliases.intersection(normalized_header))

	if has_header:
		try:
			instrument_idx = next(idx for idx, name in enumerate(normalized_header) if name in instrument_aliases)
		except StopIteration:
			instrument_idx = None
		try:
			matricula_idx = next(idx for idx, name in enumerate(normalized_header) if name in matricula_aliases)
		except StopIteration:
			matricula_idx = None
		data_idx = next((idx for idx, name in enumerate(normalized_header) if name in data_aliases), None)
		obs_idx = next((idx for idx, name in enumerate(normalized_header) if name in obs_aliases), None)
		if instrument_idx is None or matricula_idx is None:
			return JsonResponse({'success': False, 'message': 'Cabeçalho deve conter as colunas "instrumento" e "matricula".'}, status=400)
	else:
		if len(header_row) < 2:
			return JsonResponse({'success': False, 'message': 'Cada linha deve conter, ao menos, instrumento e matrícula.'}, status=400)
		instrument_idx = 0
		matricula_idx = 1
		data_idx = 2 if len(header_row) > 2 else None
		obs_idx = 3 if len(header_row) > 3 else None

	stats = {'processed': 0, 'success': 0, 'error_rows': 0}
	errors = []
	seen_codes = set()

	def register_row(row, line_number):
		instrument_value = row[instrument_idx].strip() if len(row) > instrument_idx else ''
		matricula_value = row[matricula_idx].strip() if len(row) > matricula_idx else ''
		if not instrument_value or not matricula_value:
			errors.append({'line': line_number, 'error': 'Linha sem instrumento e/ou matrícula.'})
			stats['error_rows'] += 1
			return
		code_key = instrument_value.lower()
		if code_key in seen_codes:
			errors.append({'line': line_number, 'error': 'Instrumento duplicado no arquivo.'})
			stats['error_rows'] += 1
			return
		seen_codes.add(code_key)

		instrumento = Instrumento.objects.filter(codigo__iexact=instrument_value).first()
		if not instrumento:
			errors.append({'line': line_number, 'error': f'Instrumento "{instrument_value}" não encontrado.'})
			stats['error_rows'] += 1
			return
		funcionario = Funcionario.objects.filter(matricula__iexact=matricula_value).first()
		if not funcionario:
			errors.append({'line': line_number, 'error': f'Funcionário com matrícula "{matricula_value}" não encontrado.'})
			stats['error_rows'] += 1
			return

		obs_value = row[obs_idx].strip() if obs_idx is not None and len(row) > obs_idx else ''
		timestamp = None
		if data_idx is not None and len(row) > data_idx:
			timestamp = _parse_csv_datetime(row[data_idx])
		if timestamp is None:
			timestamp = timezone.now()

		try:
			with transaction.atomic():
				FuncionarioInstrumento.objects.filter(instrumento=instrumento, ativo=True).update(ativo=False, data_fim=timestamp)
				StatusInstrumento.objects.filter(instrumento=instrumento, data_devolucao__isnull=True).update(data_devolucao=timestamp)
				posse = FuncionarioInstrumento.objects.create(
					funcionario=funcionario,
					instrumento=instrumento,
					data_inicio=timestamp,
					data_fim=None,
					observacoes=obs_value,
					ativo=True,
				)
				StatusInstrumento.objects.create(
					instrumento=instrumento,
					funcionario=funcionario,
					laboratorio=None,
					data_entrega=timestamp,
					data_devolucao=None,
					data_recebimento=None,
					observacoes=obs_value,
					tipo_status=f'Entregue ao funcionário {funcionario.nome}'
				)
			stats['success'] += 1
		except Exception as exc:
			errors.append({'line': line_number, 'error': f'Falha ao registrar entrega: {str(exc)}'})
			stats['error_rows'] += 1

	if not has_header:
		stats['processed'] += 1
		register_row(header_row, header_line)

	for row in reader:
		if not row or not any((cell or '').strip() for cell in row):
			continue
		stats['processed'] += 1
		register_row(row, reader.line_num)

	summary = f"Importação concluída ({stats['success']} entrega(s) registradas, {stats['error_rows']} linha(s) com erro)."
	return JsonResponse({
		'success': True,
		'message': summary,
		'stats': stats,
		'errors': errors,
	})


@login_required
def list_instrumentos(request):
	instrumentos = Instrumento.objects.select_related('tipo_instrumento').all().order_by('codigo')
	return render(request, 'instrumento/list.html', {'instrumentos': instrumentos})

@login_required
def detail_instrumento(request, pk):
	instrumento = get_object_or_404(Instrumento, pk=pk)
	return render(request, 'instrumento/detail.html', {'instrumento': instrumento})

@login_required
@require_http_methods(["POST"])
def designar_instrumento(request):
	"""API para designar (atribuir) um instrumento a um funcionário.

	Recebe JSON: { funcionário_id, instrumento_id, data_inicio?, data_fim?, observacoes?, assinatura? }
	`assinatura` pode ser uma data URL (data:image/png;base64,...) ou base64 cru.
	"""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			body_preview = request.body[:1000].decode('utf-8', errors='replace')
			return JsonResponse({'success': False, 'message': 'JSON inválido no corpo da requisição', 'body_preview': body_preview}, status=400)

		if not data.get('funcionario_id') or not data.get('instrumento_id'):
			return JsonResponse({'success': False, 'message': 'Campos `funcionario_id` e `instrumento_id` são obrigatórios'}, status=400)

		funcionario = get_object_or_404(Funcionario, pk=data.get('funcionario_id'))
		instrumento = get_object_or_404(Instrumento, pk=data.get('instrumento_id'))


		# bloqueia designação se estiver com funcionário ou em laboratório
		open_status = StatusInstrumento.objects.filter(instrumento=instrumento, data_devolucao__isnull=True).order_by('-data_entrega').first()
		if open_status and open_status.tipo_status:
			# enviado ao laboratório e ainda não recebido
			if open_status.tipo_status.startswith('Enviado ao laboratório') and not open_status.data_recebimento:
				return JsonResponse({'success': False, 'message': 'Instrumento indisponível: enviado ao laboratório.'}, status=400)
			# entregue a funcionário e ainda não devolvido
			if open_status.tipo_status.startswith('Entregue ao funcionário') and not open_status.data_devolucao:
				return JsonResponse({'success': False, 'message': 'Instrumento indisponível: já designado para funcionário.'}, status=400)

		data_inicio = data.get('data_inicio') or timezone.now()
		data_fim = data.get('data_fim') or None

		posse = FuncionarioInstrumento.objects.create(
			funcionario=funcionario,
			instrumento=instrumento,
			data_inicio=data_inicio,
			data_fim=data_fim,
			observacoes=data.get('observacoes', ''),
			ativo=True,
		)

		# fechar status anteriores abertos — apenas os que começaram antes ou na data da entrega
		try:
			StatusInstrumento.objects.filter(
				instrumento=instrumento,
				data_devolucao__isnull=True,
				data_entrega__lte=data_inicio,
			).update(data_devolucao=data_inicio)
		except Exception:
			pass

		# criar novo status indicando que instrumento foi entregue
		try:
			StatusInstrumento.objects.create(
				instrumento=instrumento,
				funcionario=funcionario,
				laboratorio=None,
				data_entrega=data_inicio,
				data_devolucao=None,
				observacoes=data.get('observacoes', ''),
				tipo_status=f'Entregue ao funcionário {funcionario.nome}'
			)
		except Exception:
			pass

		# opcional: salvar assinatura enviada em base64
		assinatura_b64 = data.get('assinatura')
		if assinatura_b64:
			if isinstance(assinatura_b64, str) and assinatura_b64.startswith('data:'):
				header, b64 = assinatura_b64.split(',', 1)
				try:
					ext = header.split('/')[1].split(';')[0]
				except Exception:
					ext = 'png'
			else:
				b64 = assinatura_b64
				ext = 'png'

			try:
				file_data = base64.b64decode(b64)
				filename = f'assinatura_posse_{posse.id}.{ext}'
				assinatura = AssinaturaFuncionarioInstrumento(posse=posse)
				assinatura.imagem.save(filename, ContentFile(file_data))
				assinatura.save()
			except Exception:
				pass

		# opcional: copiar assinatura de uma posse anterior
		copy_from_posse_id = data.get('copy_assinatura_from_posse_id')
		if copy_from_posse_id and not assinatura_b64:
			try:
				old_assinatura = AssinaturaFuncionarioInstrumento.objects.filter(
					posse_id=copy_from_posse_id
				).order_by('-data_assinatura').first()
				if old_assinatura:
					old_assinatura.imagem.open('rb')
					file_data = old_assinatura.imagem.read()
					old_assinatura.imagem.close()
					ext = old_assinatura.imagem.name.rsplit('.', 1)[-1] if '.' in old_assinatura.imagem.name else 'png'
					filename = f'assinatura_posse_{posse.id}.{ext}'
					nova_assinatura = AssinaturaFuncionarioInstrumento(posse=posse)
					nova_assinatura.imagem.save(filename, ContentFile(file_data))
					nova_assinatura.save()
			except Exception:
				pass

		return JsonResponse({'success': True, 'message': 'Instrumento designado com sucesso', 'posse_id': posse.id})
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)

@login_required
@require_http_methods(["POST"])
def devolver_instrumento(request):
	"""Registra a devolução de um instrumento por um funcionário."""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			body_preview = request.body[:1000].decode('utf-8', errors='replace')
			return JsonResponse({'success': False, 'message': 'JSON inválido no corpo da requisição', 'body_preview': body_preview}, status=400)

		funcionario_id = data.get('funcionario_id')
		instrumento_id = data.get('instrumento_id')
		if not funcionario_id or not instrumento_id:
			return JsonResponse({'success': False, 'message': 'Campos `funcionario_id` e `instrumento_id` são obrigatórios'}, status=400)

		funcionario = get_object_or_404(Funcionario, pk=funcionario_id)
		instrumento = get_object_or_404(Instrumento, pk=instrumento_id)

		data_devolucao_raw = data.get('data_devolucao') or data.get('data_fim')
		if data_devolucao_raw:
			try:
				devolucao_dt = parse_datetime(data_devolucao_raw)
			except Exception:
				devolucao_dt = None
			if not devolucao_dt:
				devolucao_dt = timezone.now()
		else:
			devolucao_dt = timezone.now()

		posse = FuncionarioInstrumento.objects.filter(
			funcionario=funcionario,
			instrumento=instrumento,
			ativo=True
		).order_by('-data_inicio').first()
		if not posse:
			posse = FuncionarioInstrumento.objects.filter(instrumento=instrumento, ativo=True).order_by('-data_inicio').first()
		if not posse:
			return JsonResponse({'success': False, 'message': 'Nenhuma posse ativa encontrada para este instrumento'}, status=400)
		if posse.funcionario_id != funcionario.id:
			return JsonResponse({'success': False, 'message': 'Instrumento não está vinculado ao funcionário informado'}, status=400)

		# validação cronológica: data de devolução não pode ser anterior ao início da posse
		if posse.data_inicio and devolucao_dt < posse.data_inicio:
			fmt_dev = devolucao_dt.astimezone().strftime('%d/%m/%Y %H:%M')
			fmt_ini = posse.data_inicio.astimezone().strftime('%d/%m/%Y %H:%M')
			return JsonResponse({
				'success': False,
				'message': f'A data de devolução ({fmt_dev}) não pode ser anterior à data de entrega ao funcionário ({fmt_ini}).'
			}, status=400)

		observacoes = (data.get('observacoes') or '').strip()
		posse.data_fim = devolucao_dt
		posse.ativo = False
		if observacoes:
			posse.observacoes = f"{posse.observacoes}\nDevolução: {observacoes}" if posse.observacoes else f"Devolução: {observacoes}"
		posse.save()

		StatusInstrumento.objects.filter(
			instrumento=instrumento,
			tipo_status__istartswith='Entregue ao funcionário',
			data_devolucao__isnull=True
		).update(data_devolucao=devolucao_dt)

		status = StatusInstrumento.objects.create(
			instrumento=instrumento,
			funcionario=funcionario,
			laboratorio=None,
			data_entrega=devolucao_dt,
			data_devolucao=devolucao_dt,
			data_recebimento=None,
			observacoes=observacoes,
			tipo_status=f'Devolvido pelo funcionário {funcionario.nome}'
		)

		return JsonResponse({'success': True, 'message': 'Devolução registrada com sucesso', 'posse_id': posse.id, 'status_id': status.id})
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)

@login_required
@require_http_methods(["POST"])
def enviar_para_calibracao(request):
	"""Marca instrumento como enviado ao laboratório.

	Recebe JSON: { instrumento_id, laboratorio_id? , laboratorio_nome? , observacoes? }

	AÃ§Ã£o:
	- fecha quaisquer status abertos (data_devolucao is null) preenchendo com data atual
	- fecha posses ativas (FuncionarioInstrumento) definindo data_fim
	- cria novo StatusInstrumento com tipo_status 'Enviado ao laboratório X' e data_entrega agora
	"""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			return JsonResponse({'success': False, 'message': 'JSON invÃ¡lido'}, status=400)

		instrumento_id = data.get('instrumento_id')
		if not instrumento_id:
			return JsonResponse({'success': False, 'message': 'instrumento_id obrigatório'}, status=400)

		instrumento = get_object_or_404(Instrumento, pk=instrumento_id)

		lab_name = None
		laboratorio_obj = None
		if data.get('laboratorio_id'):
			try:
				laboratorio_obj = Laboratorio.objects.get(pk=int(data.get('laboratorio_id')))
				lab_name = laboratorio_obj.nome
			except Exception:
				laboratorio_obj = None
		if not lab_name and data.get('laboratorio_nome'):
			lab_name = str(data.get('laboratorio_nome')).strip()
		if not lab_name:
			lab_name = 'externo'

		# allow client-specified send datetime (ISO 8601) via 'data_entrega'
		data_entrega_raw = data.get('data_entrega') or data.get('dataEnv') or data.get('data_envio')
		if data_entrega_raw:
			try:
				parsed = parse_datetime(data_entrega_raw)
			except Exception:
				parsed = None
			now = parsed or timezone.now()
		else:
			now = timezone.now()

		# validação cronológica: data de envio não pode ser anterior ao início do status atual
		status_aberto = StatusInstrumento.objects.filter(
			instrumento=instrumento,
			data_devolucao__isnull=True,
		).order_by('-data_entrega').first()
		if status_aberto and now < status_aberto.data_entrega:
			fmt_now = now.astimezone().strftime('%d/%m/%Y %H:%M')
			fmt_ref = status_aberto.data_entrega.astimezone().strftime('%d/%m/%Y %H:%M')
			return JsonResponse({
				'success': False,
				'message': f'A data de envio ({fmt_now}) não pode ser anterior ao último movimento registrado ({fmt_ref}).'
			}, status=400)

		# fechar status anteriores abertos — apenas os que começaram antes ou na data do envio
		try:
			StatusInstrumento.objects.filter(
				instrumento=instrumento,
				data_devolucao__isnull=True,
				data_entrega__lte=now,
			).update(data_devolucao=now)
		except Exception:
			pass

		# fechar posses ativas — apenas as que começaram antes ou na data do envio
		try:
			FuncionarioInstrumento.objects.filter(
				instrumento=instrumento,
				data_fim__isnull=True,
				data_inicio__lte=now,
			).update(data_fim=now, ativo=False)
		except Exception:
			pass

		# marcar data_recebimento apenas no último status de envio a laboratório sem recebimento
		try:
			last_without_receb = (
				StatusInstrumento.objects.filter(
					instrumento=instrumento,
					data_recebimento__isnull=True,
					tipo_status__startswith='Enviado ao laborat',
					data_entrega__lte=now,
				)
				.order_by('-data_entrega')
				.first()
			)
			if last_without_receb:
				last_without_receb.data_recebimento = now
				last_without_receb.save(update_fields=['data_recebimento'])
		except Exception:
			pass

		# criar novo status indicando envio ao laboratÃ³rio
		try:
			StatusInstrumento.objects.create(
				instrumento=instrumento,
				funcionario=None,
				laboratorio=None,
				data_entrega=now,
				data_devolucao=None,
				data_recebimento=None,
				observacoes=data.get('observacoes', ''),
				tipo_status=f'Enviado ao laboratório {lab_name}'
			)
		except Exception as e:
			return JsonResponse({'success': False, 'message': f'Erro ao criar status: {str(e)}'}, status=500)

		return JsonResponse({'success': True, 'message': f'Instrumento enviado ao laboratório {lab_name}'})
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)

@login_required
@require_http_methods(["POST"])
def receber_da_calibracao(request):
	"""Recebe instrumento da calibraÃ§Ã£o e anexa certificado.

	Espera JSON: {
		instrumento_id: int,
		laboratorio_id?: int,
		laboratorio_nome?: str,
		link: str,
		observacoes?: str,
		data_recebimento?: ISO datetime,
		data_emissao_certificado: ISO datetime (obrigatório)
	}

	Ações:
	- localiza instrumento
	- atualiza último status 'Enviado ao laboratório X' sem data_devolucao preenchendo data_devolucao/data_recebimento se aplicável
	- cria novo StatusInstrumento tipo 'Recebido do laboratório X'
	- cria CertificadoCalibracao vinculado ao status de recebimento com os dados enviados
	"""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			return JsonResponse({'success': False, 'message': 'JSON invÃ¡lido'}, status=400)

		instrumento_id = data.get('instrumento_id')
		if not instrumento_id:
			return JsonResponse({'success': False, 'message': 'instrumento_id obrigatÃ³rio'}, status=400)

		instrumento = get_object_or_404(Instrumento, pk=instrumento_id)

		# resolve laboratório nome, priorizando parâmetros e caindo para último envio
		lab_name = None
		laboratorio_obj = None
		if data.get('laboratorio_id'):
			try:
				laboratorio_obj = Laboratorio.objects.get(pk=int(data.get('laboratorio_id')))
				lab_name = laboratorio_obj.nome
			except Exception:
				laboratorio_obj = None
		if not lab_name and data.get('laboratorio_nome'):
			lab_name = str(data.get('laboratorio_nome')).strip()

		last_sent_for_name = StatusInstrumento.objects.filter(
			instrumento=instrumento,
			tipo_status__startswith='Enviado ao laboratório'
		).order_by('-data_entrega').first()
		if not lab_name and last_sent_for_name and last_sent_for_name.tipo_status:
			marker = 'Enviado ao laboratório'
			status_text = last_sent_for_name.tipo_status.strip()
			if status_text.lower().startswith(marker.lower()):
				lab_name = status_text[len(marker):].strip()

		if not lab_name:
			lab_name = 'externo'

		# parse data_recebimento ou usa agora (mantém duas referências de tempo)
		data_receb_raw = data.get('data_recebimento') or data.get('data_receb') or data.get('data')
		if data_receb_raw:
			try:
				parsed = parse_datetime(data_receb_raw)
			except Exception:
				parsed = None
			recebimento_dt = parsed or timezone.now()
		else:
			recebimento_dt = timezone.now()
		registro_dt = timezone.now()

		# data de emissão do certificado — obrigatória; é a partir dela que a
		# validade/periodicidade da calibração passa a ser contada.
		data_emissao_raw = data.get('data_emissao_certificado')
		if not data_emissao_raw:
			return JsonResponse({'success': False, 'message': 'Campo `data_emissao_certificado` é obrigatório'}, status=400)
		try:
			emissao_dt = parse_datetime(data_emissao_raw)
		except Exception:
			emissao_dt = None
		if not emissao_dt:
			return JsonResponse({'success': False, 'message': 'Data de emissão do certificado inválida'}, status=400)

		# validação cronológica: data de recebimento não pode ser anterior ao envio ao laboratório
		ultimo_envio = StatusInstrumento.objects.filter(
			instrumento=instrumento,
			tipo_status__startswith='Enviado ao laborat',
			data_recebimento__isnull=True,
		).order_by('-data_entrega').first()
		if ultimo_envio and recebimento_dt < ultimo_envio.data_entrega:
			fmt_receb = recebimento_dt.astimezone().strftime('%d/%m/%Y %H:%M')
			fmt_envio = ultimo_envio.data_entrega.astimezone().strftime('%d/%m/%Y %H:%M')
			return JsonResponse({
				'success': False,
				'message': f'A data de recebimento ({fmt_receb}) não pode ser anterior à data de envio ao laboratório ({fmt_envio}).'
			}, status=400)
		if ultimo_envio and emissao_dt < ultimo_envio.data_entrega:
			fmt_emissao = emissao_dt.astimezone().strftime('%d/%m/%Y %H:%M')
			fmt_envio = ultimo_envio.data_entrega.astimezone().strftime('%d/%m/%Y %H:%M')
			return JsonResponse({
				'success': False,
				'message': f'A data de emissão do certificado ({fmt_emissao}) não pode ser anterior à data de envio ao laboratório ({fmt_envio}).'
			}, status=400)

		# marcar data_recebimento/data_devolucao no último status de envio que estiver sem recebimento
		try:
			last_sent = StatusInstrumento.objects.filter(instrumento=instrumento, tipo_status__startswith='Enviado ao laborat', data_recebimento__isnull=True).order_by('-data_entrega').first()
			if last_sent:
				last_sent.data_recebimento = recebimento_dt
				last_sent.data_devolucao = recebimento_dt
				last_sent.save()
		except Exception:
			pass

		# determinar funcionário que está recebendo (usuário logado -> Funcionario)
		receiver_funcionario = None
		try:
			user = request.user
			if user and user.is_authenticated:
				# tentar por matrícula (username), senão por email
				receiver_funcionario = Funcionario.objects.filter(matricula=str(user.username)).first()
				if not receiver_funcionario and getattr(user, 'email', None):
					receiver_funcionario = Funcionario.objects.filter(email__iexact=user.email).first()
		except Exception:
			receiver_funcionario = None

		# criar novo status indicando recebimento do laboratório
		try:
			recv_status = StatusInstrumento.objects.create(
				instrumento=instrumento,
				funcionario=None,
				laboratorio=laboratorio_obj if laboratorio_obj else None,
				data_entrega=registro_dt,
				data_devolucao=recebimento_dt,
				data_recebimento=recebimento_dt,
				data_emissao_certificado=emissao_dt,
				observacoes=data.get('observacoes', ''),
				tipo_status=f'Recebido do laboratório {lab_name}'
			)
		except Exception as e:
			return JsonResponse({'success': False, 'message': f'Erro ao criar status de recebimento: {str(e)}'}, status=500)

		# restaurar posse do funcionário que tinha o instrumento antes do envio ao laboratório —
		# só quando o front explicitamente pede (usuário confirmou "Sim, reatribuir" no prompt).
		# Antes disso rodava sempre, então clicar em "Não" não tinha efeito nenhum.
		reatribuir = bool(data.get('reatribuir'))
		try:
			ultimo_envio = StatusInstrumento.objects.filter(
				instrumento=instrumento,
				tipo_status__istartswith='Enviado ao laboratório',
			).order_by('-data_entrega').first()

			posse_anterior = None
			if reatribuir and ultimo_envio:
				posse_anterior = FuncionarioInstrumento.objects.filter(
					instrumento=instrumento,
					funcionario__isnull=False,
					data_fim__isnull=False,
				).filter(data_fim=ultimo_envio.data_entrega).order_by('-data_inicio').first()
				if not posse_anterior:
					posse_anterior = FuncionarioInstrumento.objects.filter(
						instrumento=instrumento,
						funcionario__isnull=False,
						data_fim__isnull=False,
						data_fim__lte=ultimo_envio.data_entrega,
					).order_by('-data_fim').first()

			if posse_anterior:
				entrega_dt = timezone.now()
				FuncionarioInstrumento.objects.create(
					funcionario=posse_anterior.funcionario,
					instrumento=instrumento,
					data_inicio=entrega_dt,
					data_fim=None,
					observacoes='',
					ativo=True,
				)
				StatusInstrumento.objects.create(
					instrumento=instrumento,
					funcionario=posse_anterior.funcionario,
					laboratorio=None,
					data_entrega=entrega_dt,
					data_devolucao=None,
					data_recebimento=None,
					observacoes='',
					tipo_status=f'Entregue ao funcionário {posse_anterior.funcionario.nome}',
				)
		except Exception:
			pass

		# criar certificado vinculado
		try:
			link = data.get('link')
			if not link:
				return JsonResponse({'success': False, 'message': 'Campo `link` do certificado Ã© obrigatÃ³rio'}, status=400)

			cert = CertificadoCalibracao.objects.create(
				status=recv_status,
				link=link,
			)
		except Exception as e:
			return JsonResponse({'success': False, 'message': f'Erro ao criar certificado: {str(e)}'}, status=500)

		return JsonResponse({'success': True, 'message': 'Instrumento recebido e certificado anexado', 'certificado_id': cert.id, 'status_id': recv_status.id})
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)

@login_required
@require_http_methods(["POST"])
def registrar_status_ponto(request):
	"""Registra o status/anÃ¡lise de um PontoCalibracao.

	Espera JSON: {
		ponto_id: int,
		incerteza?: number,
		tendencia?: str,
		resultado?: 'aprovado'|'reprovado'|'condicional',
		observacoes?: str
	}

	Ações:
	- encontra o `PontoCalibracao`
	- localiza o último `CertificadoCalibracao` do instrumento relacionado
	- cria `StatusPontoCalibracao` vinculado a esse certificado e ao usuário logado (quando possível)
	"""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			return JsonResponse({'success': False, 'message': 'JSON invÃ¡lido'}, status=400)

		ponto_id = data.get('ponto_id') or data.get('ponto')
		if not ponto_id:
			return JsonResponse({'success': False, 'message': 'ponto_id Ã© obrigatÃ³rio'}, status=400)

		ponto = get_object_or_404(PontoCalibracao, pk=ponto_id)
		instrumento = ponto.instrumento

		# localizar Ãºltimo certificado do instrumento (opcional)
		last_cert = CertificadoCalibracao.objects.filter(status__instrumento=instrumento).order_by('-data_criacao').first()

		# determinar responsavel pela analise (usuÃ¡rio logado -> Funcionario)
		responsavel = None
		try:
			user = request.user
			if user and user.is_authenticated:
				responsavel = Funcionario.objects.filter(matricula=str(user.username)).first()
				if not responsavel and getattr(user, 'email', None):
					responsavel = Funcionario.objects.filter(email__iexact=user.email).first()
		except Exception:
			responsavel = None

		# mapear campos
		incerteza = data.get('incerteza') or data.get('inincerteza')
		if incerteza is not None:
			try:
				from decimal import Decimal
				incerteza = Decimal(str(incerteza))
			except Exception:
				incerteza = None

		tendencia = data.get('tendencia', '')
		resultado = data.get('resultado')
		observacoes = data.get('observacoes', '')

		media_medicoes = data.get('media_medicoes')
		if media_medicoes is not None:
			try:
				from decimal import Decimal
				media_medicoes = Decimal(str(media_medicoes))
			except Exception:
				media_medicoes = None

		status_kwargs = {
			'ponto_calibracao': ponto,
			'incerteza': incerteza,
			'media_medicoes': media_medicoes,
			'tendencia': tendencia,
			'resultado': resultado,
			'observacoes': observacoes,
			'responsavel': responsavel,
		}
		if last_cert:
			status_kwargs['certificado'] = last_cert

		status_ponto = StatusPontoCalibracao.objects.create(**status_kwargs)

		return JsonResponse({'success': True, 'message': 'Status do ponto registrado', 'status_ponto_id': status_ponto.id})
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)


@login_required
@require_GET
def analises_pontos_api(request):
	"""Lista paginada de registros de análise (StatusPontoCalibracao) de todos os instrumentos,
	com incerteza, tendência, resultado e certificado vinculado — para a tela de gestão de
	certificados/incertezas.
	"""
	qs = StatusPontoCalibracao.objects.select_related(
		'ponto_calibracao',
		'ponto_calibracao__instrumento',
		'ponto_calibracao__instrumento__tipo_instrumento',
		'certificado',
		'responsavel',
	).order_by('-data_criacao', '-id')

	search = (request.GET.get('search') or '').strip()
	if search:
		qs = qs.filter(
			Q(ponto_calibracao__instrumento__codigo__icontains=search) |
			Q(ponto_calibracao__instrumento__descricao__icontains=search) |
			Q(ponto_calibracao__descricao__icontains=search)
		)

	resultado = (request.GET.get('resultado') or '').strip().lower()
	if resultado in ('aprovado', 'reprovado'):
		qs = qs.filter(resultado=resultado)
	elif resultado == 'sem_resultado':
		qs = qs.filter(Q(resultado__isnull=True) | Q(resultado=''))

	sem_certificado = (request.GET.get('sem_certificado') or '').strip()
	if sem_certificado in ('1', 'true', 'on'):
		# "Sem certificado válido": sem vínculo algum, ou vinculado a um link que não é
		# do Google Drive (ex.: nome de arquivo colado por engano, link quebrado).
		qs = qs.filter(
			Q(certificado__isnull=True) |
			~Q(certificado__link__istartswith='https://drive.google.com/')
		)

	data_de = parse_date(request.GET.get('data_de') or '')
	if data_de:
		qs = qs.filter(data_criacao__date__gte=data_de)
	data_ate = parse_date(request.GET.get('data_ate') or '')
	if data_ate:
		qs = qs.filter(data_criacao__date__lte=data_ate)

	try:
		page = int(request.GET.get('page', 1))
	except (TypeError, ValueError):
		page = 1
	try:
		per_page = int(request.GET.get('per_page', 20))
	except (TypeError, ValueError):
		per_page = 20
	per_page = max(1, min(per_page, 200))

	paginator = Paginator(qs, per_page)
	page_obj = paginator.get_page(page)

	data = []
	for sp in page_obj.object_list:
		ponto = sp.ponto_calibracao
		instrumento = ponto.instrumento if ponto else None
		data.append({
			'id': sp.id,
			'instrumento_id': instrumento.id if instrumento else None,
			'instrumento_codigo': instrumento.codigo if instrumento else '',
			'instrumento_descricao': instrumento.descricao if instrumento else '',
			'instrumento_tipo': instrumento.tipo_instrumento.descricao if instrumento and instrumento.tipo_instrumento else '',
			'ponto_id': ponto.id if ponto else None,
			'ponto_descricao': ponto.descricao if ponto else '',
			'data_criacao': sp.data_criacao.isoformat() if sp.data_criacao else None,
			'incerteza': str(sp.incerteza) if sp.incerteza is not None else None,
			'media_medicoes': str(sp.media_medicoes) if sp.media_medicoes is not None else None,
			'tendencia': sp.tendencia or '',
			'resultado': sp.resultado,
			'observacoes': sp.observacoes or '',
			'responsavel_id': sp.responsavel_id,
			'responsavel_nome': sp.responsavel.nome if sp.responsavel else '',
			'certificado_id': sp.certificado_id,
			'certificado_link': sp.certificado.link if sp.certificado else '',
			'certificado_data': sp.certificado.data_criacao.isoformat() if sp.certificado else None,
		})

	return JsonResponse({
		'analises': data,
		'pagination': {
			'page': page_obj.number,
			'pages': paginator.num_pages or 1,
			'total': paginator.count,
			'has_next': page_obj.has_next(),
			'has_previous': page_obj.has_previous(),
			'per_page': per_page,
		}
	})


@login_required
@require_http_methods(["POST"])
def atualizar_analise_ponto(request):
	"""Atualiza um registro de análise (StatusPontoCalibracao) já existente.

	Recebe JSON: {
		id: int (obrigatório),
		incerteza?, media_medicoes?, tendencia?, resultado?, observacoes?,
		certificado_id?: int | null  (null remove o vínculo)
	}
	"""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			return JsonResponse({'success': False, 'message': 'JSON inválido'}, status=400)

		sp_id = data.get('id')
		if not sp_id:
			return JsonResponse({'success': False, 'message': '`id` é obrigatório'}, status=400)

		status_ponto = get_object_or_404(StatusPontoCalibracao, pk=sp_id)

		from decimal import Decimal, InvalidOperation

		if 'incerteza' in data:
			raw = data.get('incerteza')
			if raw in (None, ''):
				status_ponto.incerteza = None
			else:
				try:
					status_ponto.incerteza = Decimal(str(raw).replace(',', '.'))
				except InvalidOperation:
					return JsonResponse({'success': False, 'message': 'Incerteza inválida'}, status=400)

		if 'media_medicoes' in data:
			raw = data.get('media_medicoes')
			if raw in (None, ''):
				status_ponto.media_medicoes = None
			else:
				try:
					status_ponto.media_medicoes = Decimal(str(raw).replace(',', '.'))
				except InvalidOperation:
					return JsonResponse({'success': False, 'message': 'Média das medições inválida'}, status=400)

		if 'tendencia' in data:
			status_ponto.tendencia = data.get('tendencia') or ''

		if 'resultado' in data:
			resultado = data.get('resultado') or None
			if resultado and resultado not in dict(StatusPontoCalibracao.RESULTADO_CHOICES):
				return JsonResponse({'success': False, 'message': 'Resultado inválido'}, status=400)
			status_ponto.resultado = resultado

		if 'observacoes' in data:
			status_ponto.observacoes = data.get('observacoes') or ''

		if 'certificado_id' in data:
			cert_id = data.get('certificado_id')
			if not cert_id:
				status_ponto.certificado = None
			else:
				certificado = get_object_or_404(CertificadoCalibracao, pk=cert_id)
				status_ponto.certificado = certificado

		status_ponto.save()

		return JsonResponse({'success': True, 'message': 'Análise atualizada com sucesso'})
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)


@login_required
@require_GET
def certificados_instrumento_api(request):
	"""Lista os certificados de calibração de um instrumento (para o seletor de troca de certificado)."""
	instrumento_id = request.GET.get('instrumento_id')
	if not instrumento_id:
		return JsonResponse({'success': False, 'message': 'instrumento_id é obrigatório'}, status=400)

	certificados = CertificadoCalibracao.objects.filter(
		status__instrumento_id=instrumento_id
	).select_related('status').order_by('-data_criacao')

	data = [
		{
			'id': c.id,
			'link': c.link,
			'data_criacao': c.data_criacao.isoformat() if c.data_criacao else None,
			'status_tipo': c.status.tipo_status if c.status else '',
		}
		for c in certificados
	]
	return JsonResponse({'success': True, 'certificados': data})


@login_required
@require_http_methods(["POST"])
def atualizar_certificado(request):
	"""Corrige o link de um certificado de calibração já existente.

	Recebe JSON: { id: int, link: str }
	"""
	try:
		try:
			data = json.loads(request.body)
		except json.JSONDecodeError:
			return JsonResponse({'success': False, 'message': 'JSON inválido'}, status=400)

		cert_id = data.get('id')
		link = (data.get('link') or '').strip()
		if not cert_id or not link:
			return JsonResponse({'success': False, 'message': '`id` e `link` são obrigatórios'}, status=400)

		certificado = get_object_or_404(CertificadoCalibracao, pk=cert_id)
		certificado.link = link
		certificado.save(update_fields=['link'])

		return JsonResponse({'success': True, 'message': 'Certificado atualizado com sucesso'})
	except Exception as e:
		return JsonResponse({'success': False, 'message': str(e)}, status=400)
