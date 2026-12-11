//! Carry RDFLib initial bindings through SPARQL subquery projections.
use super::{anyhow_to_pyerr, term_from_python};
use oxrdf::{Term, Variable};
use pyo3::prelude::*;
use spareval::{PreparedQuery, QueryEvaluator};
use spargebra::algebra::{AggregateExpression, Expression, GraphPattern, OrderExpression};
use spargebra::term::{GroundTerm, NamedNodePattern, TermPattern};
use spargebra::Query;
use std::collections::{HashMap, HashSet};

pub(super) struct InitBindings {
    substitutions: Vec<(Variable, Term)>,
    evaluator: QueryEvaluator,
    pub(super) hidden: Vec<String>,
}

impl InitBindings {
    pub(super) fn new(
        py: Python<'_>,
        parsed: &mut Query,
        bindings: Option<HashMap<String, Py<PyAny>>>,
    ) -> PyResult<Self> {
        let mut substitutions = Vec::new();
        let mut hidden = Vec::new();
        let Some(bindings) = bindings.filter(|bindings| !bindings.is_empty()) else {
            return Ok(Self {
                substitutions,
                evaluator: QueryEvaluator::new(),
                hidden,
            });
        };

        let mut template_variables = HashSet::new();
        let is_select = matches!(parsed, Query::Select { .. });
        let pattern = match parsed {
            Query::Select { pattern, .. }
            | Query::Ask { pattern, .. }
            | Query::Describe { pattern, .. } => pattern,
            Query::Construct {
                pattern, template, ..
            } => {
                // The template can use a binding even if WHERE never mentions it.
                for triple in template {
                    for term in [&triple.subject, &triple.object] {
                        if let TermPattern::Variable(v) = term {
                            template_variables.insert(v.clone());
                        }
                    }
                    if let NamedNodePattern::Variable(v) = &triple.predicate {
                        template_variables.insert(v.clone());
                    }
                }
                pattern
            }
        };
        let mut visible = HashSet::new();
        if is_select {
            pattern.on_in_scope_variable(|v| {
                visible.insert(v.clone());
            });
        }
        for (name, term) in bindings {
            // Preserve support for sigils in binding keys.
            let Ok(variable) = Variable::new(name.trim_start_matches(['?', '$'])) else {
                continue;
            };
            // Find variables in parsed patterns and expressions. An unused binding
            // must never affect term conversion, projections, or join compatibility.
            let used = project_binding(pattern, &variable);
            if !used && !template_variables.contains(&variable) {
                continue;
            }
            if is_select && !visible.contains(&variable) {
                hidden.push(variable.as_str().to_owned());
            }
            substitutions.push((
                variable,
                term_from_python(term.bind(py)).map_err(anyhow_to_pyerr)?,
            ));
        }
        // spareval optimizes before applying runtime substitutions, so the
        // optimizer must learn about the bindings from the query itself: it
        // otherwise treats them as unbound, folding BOUND(?x) to false or
        // dropping a FILTER that reads ?x. VALUES cannot hold a blank node, so
        // such a binding runs without optimizations instead.
        let seed: Option<Vec<_>> = substitutions
            .iter()
            .map(|(_, term)| ground_term(term).map(Some))
            .collect();
        let evaluator = match seed {
            _ if substitutions.is_empty() => QueryEvaluator::new(),
            Some(row) => {
                let variables = substitutions.iter().map(|(v, _)| v.clone()).collect();
                seed_bindings(
                    pattern,
                    GraphPattern::Values {
                        variables,
                        bindings: vec![row],
                    },
                );
                QueryEvaluator::new()
            }
            None => QueryEvaluator::new().without_optimizations(),
        };
        Ok(Self {
            substitutions,
            evaluator,
            hidden,
        })
    }

    /// Prepare `query` with the bindings substituted.
    pub(super) fn prepare<'a>(&'a self, query: &'a Query) -> PreparedQuery<'a> {
        let mut prepared = self.evaluator.prepare(query);
        for (variable, term) in &self.substitutions {
            prepared = prepared.substitute_variable(variable.clone(), term.clone());
        }
        prepared
    }
}

fn ground_term(term: &Term) -> Option<GroundTerm> {
    match term {
        Term::NamedNode(node) => Some(node.clone().into()),
        Term::Literal(literal) => Some(literal.clone().into()),
        _ => None,
    }
}

/// Join `values` laterally onto the WHERE clause, below the solution
/// modifiers, so the optimizer types every nested scope with the bindings.
/// The runtime substitution binds the same values, so the rows are unchanged.
fn seed_bindings(pattern: &mut GraphPattern, values: GraphPattern) {
    use GraphPattern::*;
    match pattern {
        Slice { inner, .. }
        | Distinct { inner }
        | Reduced { inner }
        | Project { inner, .. }
        | OrderBy { inner, .. } => seed_bindings(inner, values),
        _ => {
            let right = std::mem::replace(pattern, Bgp { patterns: vec![] });
            *pattern = Lateral {
                left: Box::new(values),
                right: Box::new(right),
            };
        }
    }
}

/// Report whether scope uses the binding, and pass it through projections that
/// would otherwise prevent spareval from binding it in their inner patterns.
fn project_binding(pattern: &mut GraphPattern, variable: &Variable) -> bool {
    use GraphPattern::*;
    match pattern {
        Project { inner, variables } => {
            let used = project_binding(inner, variable);
            if variables.contains(variable) {
                true
            } else {
                if used {
                    variables.push(variable.clone());
                }
                used
            }
        }
        Minus { left, right } if disjoint_projections(left, right) => {
            // MINUS cannot remove a row when its operands project disjoint
            // names. Apply this before adding bindings to either projection.
            let left = std::mem::replace(left, Box::new(Bgp { patterns: vec![] }));
            *pattern = *left;
            project_binding(pattern, variable)
        }
        Join { left, right }
        | Union { left, right }
        | Minus { left, right }
        | Lateral { left, right } => {
            let left_uses = project_binding(left, variable);
            let right_uses = project_binding(right, variable);
            left_uses || right_uses
        }
        LeftJoin {
            left,
            right,
            expression,
        } => {
            let left_uses = project_binding(left, variable);
            let right_uses = project_binding(right, variable);
            let expression_uses = expression
                .as_mut()
                .is_some_and(|e| project_in_expression(e, variable));
            left_uses || right_uses || expression_uses
        }
        Filter { inner, expr }
        | Extend {
            inner,
            expression: expr,
            ..
        } => {
            let inner_uses = project_binding(inner, variable);
            let expression_uses = project_in_expression(expr, variable);
            inner_uses
                || expression_uses
                || matches!(pattern, Extend { variable: target, .. } if target == variable)
        }
        OrderBy { inner, expression } => {
            let mut used = project_binding(inner, variable);
            for order in expression {
                let (OrderExpression::Asc(expr) | OrderExpression::Desc(expr)) = order;
                used |= project_in_expression(expr, variable);
            }
            used
        }
        Group {
            inner,
            variables,
            aggregates,
        } => {
            let mut used = project_binding(inner, variable) || variables.contains(variable);
            for (target, aggregate) in aggregates {
                used |= target == variable;
                if let AggregateExpression::FunctionCall { expr, .. } = aggregate {
                    used |= project_in_expression(expr, variable);
                }
            }
            used
        }
        Graph { inner, name } | Service { inner, name, .. } => {
            project_binding(inner, variable)
                || matches!(name, NamedNodePattern::Variable(name) if name == variable)
        }
        Distinct { inner } | Reduced { inner } | Slice { inner, .. } => {
            project_binding(inner, variable)
        }
        Bgp { .. } | Path { .. } | Values { .. } => {
            let mut used = false;
            pattern.on_in_scope_variable(|v| used |= v == variable);
            used
        }
    }
}

fn disjoint_projections(left: &GraphPattern, right: &GraphPattern) -> bool {
    fn projected_variables(pattern: &GraphPattern) -> Option<&[Variable]> {
        match pattern {
            GraphPattern::Project { variables, .. } => Some(variables),
            GraphPattern::Distinct { inner }
            | GraphPattern::Reduced { inner }
            | GraphPattern::Slice { inner, .. } => projected_variables(inner),
            _ => None,
        }
    }
    match (projected_variables(left), projected_variables(right)) {
        (Some(left), Some(right)) => left.iter().all(|name| !right.contains(name)),
        _ => false,
    }
}

// EXISTS and NOT EXISTS can embed graph patterns anywhere an expression is valid.
fn project_in_expression(expr: &mut Expression, variable: &Variable) -> bool {
    use Expression::*;
    match expr {
        Exists(pattern) => project_binding(pattern, variable),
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
            let left_uses = project_in_expression(a, variable);
            let right_uses = project_in_expression(b, variable);
            left_uses || right_uses
        }
        In(a, args) => {
            let mut used = project_in_expression(a, variable);
            for arg in args {
                used |= project_in_expression(arg, variable);
            }
            used
        }
        UnaryPlus(a) | UnaryMinus(a) | Not(a) => project_in_expression(a, variable),
        If(a, b, c) => {
            let mut used = false;
            for arg in [a, b, c] {
                used |= project_in_expression(arg, variable);
            }
            used
        }
        Coalesce(args) | FunctionCall(_, args) => {
            let mut used = false;
            for arg in args {
                used |= project_in_expression(arg, variable);
            }
            used
        }
        Variable(v) | Bound(v) => v == variable,
        NamedNode(_) | Literal(_) => false,
    }
}
