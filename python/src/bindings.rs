//! Carry RDFLib initial bindings through SPARQL subquery projections.
use super::{anyhow_to_pyerr, term_from_python};
use oxrdf::{Term, Variable};
use pyo3::prelude::*;
use spareval::{PreparedQuery, QueryEvaluator};
use spargebra::algebra::{AggregateExpression, Expression, GraphPattern, OrderExpression};
use spargebra::Query;
use std::collections::HashMap;

pub(super) struct InitBindings {
    substitutions: Vec<(Variable, Term)>,
    pub(super) hidden: Vec<String>,
}

impl InitBindings {
    pub(super) fn new(
        py: Python<'_>,
        parsed: &mut Query,
        bindings: Option<HashMap<String, Py<PyAny>>>,
    ) -> PyResult<Self> {
        let mut substitutions = Vec::new();
        for (name, term) in bindings.into_iter().flatten() {
            // A name outside the SPARQL variable grammar cannot occur in the query.
            if let Ok(variable) = Variable::new(name.trim_start_matches(['?', '$'])) {
                substitutions.push((
                    variable,
                    term_from_python(term.bind(py)).map_err(anyhow_to_pyerr)?,
                ));
            }
        }
        let mut hidden = Vec::new();
        if !substitutions.is_empty() {
            let is_select = matches!(parsed, Query::Select { .. });
            let (Query::Select { pattern, .. }
            | Query::Construct { pattern, .. }
            | Query::Ask { pattern, .. }
            | Query::Describe { pattern, .. }) = parsed;
            if is_select {
                let mut visible = std::collections::HashSet::new();
                pattern.on_in_scope_variable(|v| {
                    visible.insert(v);
                });
                hidden.extend(
                    substitutions
                        .iter()
                        .filter(|(v, _)| !visible.contains(v))
                        .map(|(v, _)| v.as_str().to_owned()),
                );
            }
            // spareval passes a substitution into a subquery only when the
            // subquery projects it. Keep the original public SELECT columns.
            project_bindings(pattern, &substitutions);
        }
        Ok(Self {
            substitutions,
            hidden,
        })
    }

    pub(super) fn evaluator(&self) -> QueryEvaluator {
        let evaluator = QueryEvaluator::new();
        if self.substitutions.is_empty() {
            evaluator
        } else {
            // spareval optimizes before applying runtime substitutions. For
            // example it can fold BOUND(?x) to false in an empty pattern.
            evaluator.without_optimizations()
        }
    }

    pub(super) fn apply<'a>(&self, mut query: PreparedQuery<'a>) -> PreparedQuery<'a> {
        for (variable, term) in &self.substitutions {
            query = query.substitute_variable(variable.clone(), term.clone());
        }
        query
    }
}

fn project_bindings(pattern: &mut GraphPattern, bindings: &[(Variable, Term)]) {
    use GraphPattern::*;
    match pattern {
        Project { inner, variables } => {
            for (v, _) in bindings {
                if !variables.contains(v) {
                    variables.push(v.clone());
                }
            }
            project_bindings(inner, bindings);
        }
        Join { left, right }
        | Union { left, right }
        | Minus { left, right }
        | Lateral { left, right } => {
            project_bindings(left, bindings);
            project_bindings(right, bindings);
        }
        LeftJoin {
            left,
            right,
            expression,
        } => {
            project_bindings(left, bindings);
            project_bindings(right, bindings);
            if let Some(expr) = expression {
                project_in_expression(expr, bindings);
            }
        }
        Filter { inner, expr }
        | Extend {
            inner,
            expression: expr,
            ..
        } => {
            project_bindings(inner, bindings);
            project_in_expression(expr, bindings);
        }
        OrderBy { inner, expression } => {
            project_bindings(inner, bindings);
            for order in expression {
                let (OrderExpression::Asc(expr) | OrderExpression::Desc(expr)) = order;
                project_in_expression(expr, bindings);
            }
        }
        Group {
            inner, aggregates, ..
        } => {
            project_bindings(inner, bindings);
            for (_, agg) in aggregates {
                if let AggregateExpression::FunctionCall { expr, .. } = agg {
                    project_in_expression(expr, bindings);
                }
            }
        }
        Graph { inner, .. }
        | Distinct { inner }
        | Reduced { inner }
        | Slice { inner, .. }
        | Service { inner, .. } => project_bindings(inner, bindings),
        Bgp { .. } | Path { .. } | Values { .. } => {}
    }
}

// EXISTS and NOT EXISTS embed graph patterns anywhere an expression is valid.
fn project_in_expression(expr: &mut Expression, bindings: &[(Variable, Term)]) {
    use Expression::*;
    match expr {
        Exists(pattern) => project_bindings(pattern, bindings),
        Or(a, b)
        | And(a, b)
        | Equal(a, b)
        | SameTerm(a, b)
        | Greater(a, b)
        | GreaterOrEqual(a, b)
        | Less(a, b)
        | LessOrEqual(a, b)
        | Add(a, b)
        | Subtract(a, b)
        | Multiply(a, b)
        | Divide(a, b) => {
            project_in_expression(a, bindings);
            project_in_expression(b, bindings);
        }
        In(a, args) => {
            project_in_expression(a, bindings);
            for e in args {
                project_in_expression(e, bindings);
            }
        }
        UnaryPlus(a) | UnaryMinus(a) | Not(a) => project_in_expression(a, bindings),
        If(a, b, c) => {
            for e in [a, b, c] {
                project_in_expression(e, bindings);
            }
        }
        Coalesce(args) | FunctionCall(_, args) => {
            for e in args {
                project_in_expression(e, bindings);
            }
        }
        NamedNode(_) | Literal(_) | Variable(_) | Bound(_) => {}
    }
}
